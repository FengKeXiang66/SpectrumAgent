import { useEffect, useLayoutEffect, useState } from 'react';
import type { DatasetReference } from '../datasets/types.ts';
import { annotations } from './api.ts';
import { AcquisitionScope } from './ReferenceQuality.tsx';
import { describeAnnotationError, type FolderRule, type ImportTreeScope, type TreePreview, type Label } from './types.ts';
import { automatic, type ReferenceRow, type ReferenceCatalog, type QuickState } from './auto-api.ts';

type Picture = DatasetReference & {shape?:[number,number,number]};
export type Source = 'folder' | 'folder_spectral' | 'direct';
type Catalog = { key:string; states:Record<string,QuickState>; rows:ReferenceRow[];
  rescans?:ReferenceCatalog['rescans'];
  folderSkipped?:Record<string,string>;
  expectations?:ReferenceCatalog['expectations']; expectedOnly?:boolean; folder?:ImportTreeScope|null; directories?:Record<string,string>; error?:string };

export function sampleChoices(rows:ReferenceRow[]) {
  return rows.filter(r=>!r.reason && !r.reserved && (
    (r.purpose==='reference' && r.allowed && r.object_id.trim()) ||
    (r.unregistered && r.purpose==='exclude' && !r.allowed)
  ));
}

export function coverage(rows:ReferenceRow[]) {
  const groups = new Map<string,Set<string>>();
  const images = new Map<string,Set<string>>();
  for(const row of rows) {
    if(!groups.has(row.label_id)) {
      groups.set(row.label_id,new Set());
      images.set(row.label_id,new Set());
    }
    const code=row.object_id.trim().normalize('NFKC').toLowerCase();
    if(code) groups.get(row.label_id)!.add(code);
    images.get(row.label_id)!.add(row.cube_id);
  }
  return {groups,images,ready:groups.size>=2 && rows.every(row=>
    row.object_id.trim() && groups.get(row.label_id)!.size>=2 && images.get(row.label_id)!.size>=2)};
}

function toggle(set:Set<string>, key:string) {
  const next=new Set(set);
  if(next.has(key)) next.delete(key); else next.add(key);
  return next;
}

export function oversizedImage(r:Picture) {
  const shape='dataset' in r ? r.dataset.shape : r.shape;
  return !!shape && (Math.max(shape[0],shape[1])>4096 || shape[0]*shape[1]>2_000_000);
}

export function useCatalog(id:string, records:Picture[], active:boolean, version:string) {
  const [catalog,setCatalog]=useState<Catalog>();
  const [retry,setRetry]=useState(0);
  const ids=records.filter(r=>!oversizedImage(r)).map(r=>r.id);
  const key=JSON.stringify([id,ids,version,retry]);
  useEffect(()=>{
    if(!active){setCatalog(undefined);return;}
    let current=true;
    async function scan() {
      const states:Record<string,QuickState>={};
      const rescans:NonNullable<ReferenceCatalog['rescans']>={};
      let first:ReferenceCatalog|undefined;
      let expectedOnly=false;
      const expectations:NonNullable<ReferenceCatalog['expectations']>={};
      const folderSkipped:Record<string,string>={};
      for(let i=0;i<ids.length || i===0;i+=1000) {
        const result=await automatic.references(id,{action:'catalog',remaining_only:true,
          targets:ids.slice(i,i+1000),grouping:'object'});
        if(!current)return;
        first??=result;
        expectedOnly ||= !!result.expected_only;
        Object.assign(states,result.quick_status);
        Object.assign(rescans,result.rescans);
        Object.assign(expectations,result.expectations);
        Object.assign(folderSkipped,result.folder_skipped);
      }
      setCatalog({key,states,rescans,expectations,folderSkipped,rows:sampleChoices(first?.rows??[]),
        expectedOnly,folder:!expectedOnly && ids.length<=1000 ? first?.folder_scope : undefined,directories:first?.folder_directories});
    }
    void scan().catch(e=>{if(current)setCatalog({key,states:{},rows:[],error:describeAnnotationError(e)});});
    return ()=>{current=false;};
  },[key,active]);
  return {catalog:catalog?.key===key ? catalog : undefined, refresh:()=>setRetry(n=>n+1)};
}

// Use the exact same restricted image list for preview, association and SAM.
export function folderRequest(catalog:Catalog|undefined, ids:string[], overrides:Record<string,FolderRule>) {
  const base=catalog?.folder;
  if(!base || !ids.length || ids.length>1000)return;
  const dirs=new Set(ids.map(id=>catalog.directories?.[id]));
  if(dirs.has(undefined))return;
  const rules=base.rules?.filter(rule=>dirs.has(rule.directory)).map(rule=>
    Object.prototype.hasOwnProperty.call(overrides,rule.directory) ? overrides[rule.directory] : rule);
  if(rules?.length!==dirs.size)return;
  return {...base,cube_ids:ids,rules};
}

export function useFolderPlan(catalog:Catalog|undefined, ids:string[], active:boolean, spectral=false) {
  const mappingKey=JSON.stringify([catalog?.folder?.project_id,catalog?.folder?.root]);
  const [mapping,setMapping]=useState<{key:string;overrides:Record<string,FolderRule>}>();
  const overrides:Record<string,FolderRule>=mapping?.key===mappingKey ? mapping.overrides : {};
  const [checked,setChecked]=useState<{key:string;request:ImportTreeScope;plan?:TreePreview;error?:string}>();
  const base=active ? folderRequest(catalog,ids,overrides) : undefined;
  // After filtering sibling folders to one class, only its own directory may
  // be registered. Bind both preview and apply to that narrower root.
  const only=base?.rules?.length===1 ? base.rules[0] : undefined;
  const scope=base && only && only.directory!=='.' && only.directory!=='..' && !/[\\/]/.test(only.directory)
    ? {...base,root:base.root+(base.root.includes('\\')?'\\':'/')+only.directory,rules:[{...only,directory:'.'}]}
    : base;
  const request=scope && spectral ? {...scope,mode:'folder_spectral' as const} : scope;
  const key=JSON.stringify([catalog?.key,request]);
  useLayoutEffect(()=>{
    // Leaving a scope invalidates its ticket even if the user switches back
    // before the next debounced preview has returned.
    setChecked(undefined);
    if(!request)return;
    if(request.rules?.some(rule=>rule.name!==undefined && !rule.name.trim())) {
      setChecked({key,request,error:'请填写类别名称，或改选已有标签。'});
      return;
    }
    let current=true;
    const timer=setTimeout(()=>{
      void annotations.importTreePreview(request).then(plan=>{
        if(!current)return;
        const conflict=plan.matched!==request.cube_ids.length || plan.changes.length ||
          plan.candidates.some(c=>c.sample_count && (!c.prefill_allowed || c.other_labels || !c.same_class));
        setChecked({key,request,plan,error:conflict?'目录或图片类别有冲突，请修改映射或在数据页核对原有关联。':''});
      }).catch(e=>{if(current)setChecked({key,request,error:describeAnnotationError(e)});});
    },180);
    return ()=>{current=false;clearTimeout(timer);};
  },[key]);
  const result=checked?.key===key ? checked : undefined;
  const change=(directory:string,value:string,name?:string)=>{
    const next={...overrides};
    if(name!==undefined) next[directory]={directory,name,same_class:true};
    else if(!value)delete next[directory];
    else next[directory]={directory,label_id:value,same_class:true};
    setMapping({key:mappingKey,overrides:next});
  };
  return {request:result?.request??request,displayRules:base?.rules,plan:result?.plan,error:result?.error,change,overrides};
}

export function FolderOptions({folder,labels,locked}:{folder:ReturnType<typeof useFolderPlan>;labels:Label[];locked:boolean}) {
  const {request,plan,error,change}=folder;
  if(!request)return <p className="annotation-hint">没有可直接赋类的目录。请核对图片范围和目录层级，或换用其他来源。</p>;
  return <>
    {plan && <div className="ap-classes" aria-label="按类别统计">
      {plan.candidates.filter(c=>c.sample_count).map(c=><div key={c.directory}>
        <i style={{backgroundColor:c.color_hex}}/><strong>{c.name}{!c.reuse && <small> · 新建</small>}</strong>
        <span>{c.sample_count} 张</span>
      </div>)}
    </div>}
    {!plan && !error && <p role="status">正在核对目录和源文件…</p>}
    {error && <p role="alert" className="annotation-warning">{error}</p>}
    <details className="ap-mapping">
      <summary>修改类别对应关系</summary>
      {folder.displayRules?.map(rule=>{
        const dir=rule.directory;
        const custom=folder.overrides[dir]?.name!==undefined;
        return <div className="aq-mapping" key={dir}>
          <label>
            <span>{dir==='.' ? request.root : dir}</span>
            <select disabled={locked} value={custom?'custom':rule.label_id??''}
              onChange={e=>change(dir,e.target.value,e.target.value==='custom'?rule.name??'':undefined)}>
              <option value="">使用目录名称</option>
              {labels.filter(l=>!l.is_background).map(l=><option key={l.id} value={l.id}>{l.name}</option>)}
              <option value="custom">自定义名称…</option>
            </select>
          </label>
          {custom && <input type="text" aria-label={dir+' 对应类别'} maxLength={128} disabled={locked}
            value={rule.name} onChange={e=>change(dir,'',e.target.value)}/>}
        </div>;
      })}
    </details>
    <small className="ap-caption">启动后将关联目录类别，请确保同一目录内的目标同类。</small>
  </>;
}

export function useSamples(catalog:Catalog|undefined, requireObject=false) {
  const [crossAcquisition,setCrossAcquisition]=useState(false);
  const [omitted,setOmitted]=useState(new Set<string>());
  const [names,setNames]=useState<Record<string,string>>({});
  const rows=(catalog?.rows??[]).map(r=>r.unregistered && (requireObject || names[r.key]!==undefined)
    ? {...r,object_id:names[r.key]??''} : r);
  const selected=rows.filter(r=>!omitted.has(r.key));
  const fresh=selected.filter(r=>r.unregistered);
  return {rows,omitted,selected,fresh,requireObject,crossAcquisition,setCrossAcquisition,...coverage(selected),
    select:(key:string)=>setOmitted(toggle(omitted,key)),
    edit:(key:string,value:string)=>setNames({...names,[key]:value})};
}

export function SampleOptions({samples,locked,purify=false}:{samples:ReturnType<typeof useSamples>;locked:boolean;purify?:boolean}) {
  const {rows,selected,groups,images,omitted,fresh,ready}=samples;
  return <>
    <div className="aq-tags">{Array.from(groups,([id,items])=><span key={id}>
      {selected.find(r=>r.label_id===id)?.name} · {items.size} 件 / {images.get(id)?.size} 图
    </span>)}</div>
    {!!rows.length && <AcquisitionScope checked={samples.crossAcquisition} onChange={samples.setCrossAcquisition} disabled={locked}/>}
    {!rows.length ? <p className="annotation-hint">尚无可用的人工样本。请确认标注已保存，并在样本管理中查看未纳入原因及授权。</p> :
      !purify && !ready && <p className="annotation-hint">参考样本不足，可改用区域内部取样提纯。</p>}
    {selected.length>256 && <p className="annotation-warning">每次最多使用 256 个区域，请取消部分样本。</p>}
    {!!rows.length && <details><summary>核对样本与实物编号 · 已选 {selected.length} 个</summary>
      <div className="aq-list">{rows.map(r=><div key={r.key}>
        <label><input type="checkbox" disabled={locked} checked={!omitted.has(r.key)} onChange={()=>samples.select(r.key)}/>
          {r.name} · {r.image}</label>
        <input type="text" aria-label={r.image+' '+r.name+' 实物编号'} maxLength={80} value={r.object_id}
          disabled={locked || !r.unregistered || omitted.has(r.key)} onChange={e=>samples.edit(r.key,e.target.value)}/>
      </div>)}</div>
    </details>}
    {!!fresh.length && <p className="annotation-hint">将授权 {fresh.length} 个新区域用于本项目。{samples.requireObject?'请展开上方列表填写真实实物编号，':'请填写实物编号，'}同一实物请使用相同编号，测试样品请取消勾选。</p>}
  </>;
}

export async function freezeSamples(id:string, samples:ReturnType<typeof useSamples>, targets:string[], refine:boolean|'purify'=true, angleLimit?:number, allowEmpty=false) {
  if(samples.fresh.length) {
    await automatic.references(id,{action:'configure',remaining_only:true,grouping:'object',
      changes:samples.fresh.map(({key,revision,object_id,batch})=>({
        key,revision,object_id:object_id.trim(),batch,purpose:'reference',allowed:true
      }))});
  }
  const scope={remaining_only:true,cross_acquisition:samples.crossAcquisition,selected:samples.selected.map(r=>r.key),targets,grouping:'object' as const,
    edge_mode:refine==='purify'?'purify' as const:refine?'spectral' as const:'sam' as const, ...(angleLimit ? {angle_limit:angleLimit} : {})};
  const preview=await automatic.references(id,{action:'preview',...scope});
  if (!preview.examples.length) {
    if(allowEmpty)return undefined;
    const skipped=preview.skipped??[];
    const reasons=skipped.slice(0,3).map(r=>r.name+' · '+r.image+' / '+r.region_id+'：'+r.reason);
    if (skipped.length>3) reasons.push('另有 '+(skipped.length-3)+' 条，请在「管理样本与授权」中预览全部原因');
    throw new Error([preview.params.reason,...reasons].join('。'));
  }
  const chosen=new Map(samples.selected.map(row=>[row.key,row]));
  if(preview.examples.some(row=>{
    const prior=chosen.get(row.key);
    return !prior || row.object_id.trim()!==prior.object_id.trim() || row.batch!==prior.batch ||
      row.cube_id!==prior.cube_id || row.label_id!==prior.label_id || row.origin!==prior.origin ||
      row.revision!==prior.revision+(prior.unregistered?1:0);
  }))throw new Error('参考授权或实物信息已变化，请重新核对。');
  const frozen=await automatic.references(id,{action:'freeze',...scope,preview:preview.preview});
  if(frozen.preview!==preview.preview)throw new Error('样本有变化，请重新核对。');
  return frozen.preview;
}
