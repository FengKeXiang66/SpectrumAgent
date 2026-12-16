import { useEffect, useRef, useState } from 'react';
import type { DatasetReference } from '../datasets/types.ts';
import { annotations } from './api.ts';
import type { ImportTreeScope, TreePreview } from './types.ts';
import { automatic, type ReferenceRow, type QuickState } from './auto-api.ts';
import { preparation, type PreparationJob } from './preparation-api.ts';
import { describeAnnotationError, type Label, type SamView } from './types.ts';

type Picture = DatasetReference & {shape?:[number,number,number]};
type Props = {
  id:string; records:Picture[]; labels:Label[]; locked:boolean; view:SamView;
  close():void; started(job:PreparationJob, folder?:boolean):void;
};

export function sampleChoices(rows:ReferenceRow[]) {
  return rows.filter(r=>!r.reason && !r.reserved && (
    (r.purpose==='reference' && r.allowed && r.object_id.trim()) ||
    (r.unregistered && r.purpose==='exclude' && !r.allowed)
  )).map(r=>r.unregistered ? {...r,object_id:'样本-'+r.key.slice(0,10)} : r);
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

export default function QuickAnnotation({id,records,labels,locked,view,close,started}:Props) {
  const dialog=useRef<HTMLDialogElement>(null);
  const running=useRef(false);
  const [rows,setRows]=useState<ReferenceRow[]>([]);
  const [remaining,setRemaining]=useState<Picture[]>([]);
  const [states,setStates]=useState<Record<string,QuickState>>({});
  const [folderScope,setFolderScope]=useState<ImportTreeScope>();
  const [byFolder,setByFolder]=useState(false);
  const [folderApplied,setFolderApplied]=useState(false);
  const [plan,setPlan]=useState<TreePreview>();
  const [scanning,setScanning]=useState(false);
  const [omitted,setOmitted]=useState(new Set<string>());
  const [loading,setLoading]=useState(true);
  const [step,setStep]=useState('');
  const [authorized,setAuthorized]=useState(false);
  const [error,setError]=useState('');
  // The parent keys the dialog by project, image scope and label identities.
  const [eligible]=useState(()=>records.filter(r=>{
    const shape='dataset' in r ? r.dataset.shape : r.shape;
    return !shape || (Math.max(shape[0],shape[1])<=4096 && shape[0]*shape[1]<=1_000_000);
  }));
  useEffect(()=>{
    const element=dialog.current!;
    element.showModal();
    let active=true;
    async function load() {
      const status:Record<string,QuickState>={};
      for(let i=0;i<eligible.length || i===0;i+=1000) {
        const result=await automatic.references(id,{action:'catalog',remaining_only:true,
          targets:eligible.slice(i,i+1000).map(r=>r.id),grouping:'object'});
        if(!active)return;
        Object.assign(status,result.quick_status);
        if(i===0) {
          const choices=sampleChoices(result.rows);
          setRows(choices);
          const scope=result.folder_scope;
          if(scope && eligible.length<=1000) {
            setFolderScope(scope);
            const covered=coverage(choices);
            setByFolder(!covered.ready || scope.rules?.some(rule=>!covered.groups.has(rule.label_id??''))===true
              || !Object.values(status).some(state=>state==='new'||state==='pending'));
          }
        }
      }
      if(active){
        setStates(status);
        setRemaining(eligible.filter(row=>['new','pending'].includes(status[row.id])));
      }
    }
    load().catch(e=>{if(active)setError(describeAnnotationError(e));})
      .finally(()=>{if(active)setLoading(false);});
    return ()=>{active=false;element.close();};
  },[id,eligible]);

  useEffect(()=>{
    if(!folderScope || !byFolder)return;
    let active=true;
    setScanning(true);setPlan(undefined);setError('');
    annotations.importTreePreview(folderScope).then(value=>{
      if(!active)return;
      if(value.matched!==folderScope.cube_ids.length || value.changes.length ||
         value.candidates.some(c=>c.sample_count && (!c.prefill_allowed || c.other_labels || !c.same_class))) {
        setError('目录或图片类别有冲突，请在数据页「按文件夹赋类」核对映射。');
      } else setPlan(value);
    }).catch(e=>{if(active)setError(describeAnnotationError(e));})
      .finally(()=>{if(active)setScanning(false);});
    return ()=>{active=false;};
  },[folderScope,byFolder]);

  const selected=rows.filter(r=>!omitted.has(r.key));
  const fresh=selected.filter(r=>r.unregistered);
  const targets=remaining.filter(r=>!omitted.has(r.id)).slice(0,1000).map(r=>r.id);
  const {groups,images,ready}=coverage(selected);
  const canStart=!locked && !step && !loading && (byFolder ? !!plan && !scanning :
    ready && targets.length>0 && selected.length<=256);
  const counts=(state:QuickState)=>Object.values(states).filter(v=>v===state).length;
  const skipped=[
    ['已保存',counts('saved')],['有草稿',counts('draft')],['核查中',counts('review')],
    ['生成中',counts('busy')],['用途受限',counts('protected')],['任务需检查',counts('unavailable')],
    ['超出尺寸',records.length-eligible.length],['需重新搜索',byFolder?0:counts('retry')]
  ].filter(([,n])=>n).map(([reason,n])=>reason+' '+n+' 张').join('，');

  async function start() {
    if(!canStart || running.current)return;
    running.current=true;
    setError('');
    try {
      if(byFolder && folderScope && plan){
        setStep('正在核对目录…');
        const receipt=await annotations.importTreeApply({...folderScope,preview_token:plan.preview_token});
        setFolderApplied(true);
        setStep('正在准备候选…');
        const job=await preparation.start(id,{request_id:crypto.randomUUID(),cube_ids:folderScope.cube_ids,
          method:'sam',folder_batch:receipt.batch_id,sam:{revision:0,view,model_id:null,class_mapping:{},
            edge_trim_radius:1,points_per_side:8,min_pixels:16}});
        started(job,true);
        return;
      }
      if(fresh.length) {
        setStep('正在登记样本…');
        const result=await automatic.references(id,{action:'configure',remaining_only:true,grouping:'object',
          changes:fresh.map(({key,revision,object_id,batch})=>({
            key,revision,object_id:object_id.trim(),batch,purpose:'reference',allowed:true
          }))});
        setAuthorized(true);
        const updated=new Map(sampleChoices(result.rows).map(r=>[r.key,r]));
        setRows(old=>old.flatMap(r=>updated.get(r.key)??[]));
      }
      setStep('正在核对样本和图片…');
      const scope={remaining_only:true,selected:selected.map(r=>r.key),targets,grouping:'object' as const};
      const preview=await automatic.references(id,{action:'preview',...scope});
      const frozen=await automatic.references(id,{action:'freeze',...scope,preview:preview.preview});
      if(frozen.preview!==preview.preview)throw new Error('样本有变化，请重新核对。');
      setStep('正在启动…');
      const job=await preparation.start(id,{request_id:crypto.randomUUID(),cube_ids:targets,method:'sam',
        sam:{reference_id:frozen.preview,revision:0,view,model_id:null,class_mapping:{},
          edge_trim_radius:1,points_per_side:8,min_pixels:16}});
      started(job);
    } catch(e) {
      setError(describeAnnotationError(e));
    } finally {
      running.current=false;
      setStep('');
    }
  }

  return <dialog ref={dialog} className="aw-quick-dialog" aria-label="用样本标注剩余图片"
    onCancel={e=>{e.preventDefault();if(!running.current)close();}}>
    <h2>{byFolder?'按文件夹标注剩余图片':'用样本标注剩余图片'}</h2>
    <p>核查并点击「确认保存」后才写入标注文件。</p>
    {loading ? <p role="status">正在查找项目样本和未标注图片…</p> :
      <fieldset disabled={!!step}>
        {folderScope && <div className="aq-method">
          <button aria-pressed={!byFolder} onClick={()=>{setByFolder(false);setError('');setPlan(undefined);}}>用人工样本</button>
          <button aria-pressed={byFolder} onClick={()=>setByFolder(true)}>按文件夹</button>
        </div>}
        {byFolder && folderScope ? <>
          <p>无需补标样本。请确认每个目录中的目标都属于对应类别。</p>
          {scanning && <p role="status">正在检查目录和源文件…</p>}
          {plan && <>
            <div className="aq-folders">{plan.candidates.filter(c=>c.sample_count>0).map(c=>
              <div key={c.directory}><span>{c.directory==='.'?plan.root:c.directory}</span>
                <strong>→　{c.name}{!c.reuse && '（新建）'}</strong><span>{c.sample_count} 张</span></div>)}</div>
            <p>共 {plan.matched} 张，{counts('pending')>0 && '复用 '+counts('pending')+' 张已有候选'}{counts('pending')>0 && plan.matched>counts('pending') && '，'}{plan.matched>counts('pending') && '自动分割 '+(plan.matched-counts('pending'))+' 张'}。</p>
            <p className="aq-notice">将关联图片类别，自动标出可靠前景。核对后点击「确认保存」才会写入文件。</p>
          </>}
        </> : <>
        <div className="aq-counts">
          <div>已选样本<strong>{selected.length} 个区域</strong></div>
          <div>已选类别<strong>{groups.size} 类</strong></div>
          <div>本次处理<strong>{targets.length} 张图片</strong></div>
        </div>
        <div className="aq-tags">{labels.filter(l=>!l.is_background).map(l=>{
          const n=groups.get(l.id)?.size??0;
          return <span key={l.id} className={n<2 || (images.get(l.id)?.size??0)<2?'aq-low':''}>
            {l.name} · {n===0?'未选样本':n+' 件 / '+images.get(l.id)?.size+' 图'}</span>;
        })}</div>
        {!error && (!remaining.length ? <p>当前范围没有待处理图片。可在标注页打开已有候选继续核查，或回数据页导入更多图片。</p>
          : !ready ? <p className="aq-alert">请先标注并确认保存至少两类样本。每类至少需要两件不同实物，分布在不同图片中。</p>
          : <p>仅推荐已选类别。可复用 {counts('pending')} 张图片中尚未核查的候选。</p>)}
        {selected.length>256 && <p className="aq-alert">一次最多用 256 个区域，请在下方取消部分样本。</p>}
        {rows.length>0 && remaining.length>0 && <details>
          <summary>核对样本与实物编号</summary>
          <div className="aq-list">{rows.map(r=><div key={r.key}>
            <label><input type="checkbox" checked={!omitted.has(r.key)} onChange={()=>setOmitted(toggle(omitted,r.key))}/>
              {r.name} · {r.image} · {r.pixels} 像素</label>
            <input type="text" aria-label={r.image+' '+r.name+' 实物编号'} maxLength={80} value={r.object_id}
              disabled={!r.unregistered || omitted.has(r.key)} onChange={e=>setRows(rows.map(row=>
                row.key===r.key?{...row,object_id:e.target.value}:row))}/>
          </div>)}</div>
        </details>}
        {remaining.length>0 && <details>
          <summary>调整处理范围 · 共 {remaining.length} 张待处理{remaining.length>1000?'，本次取前 1000 张':''}</summary>
          <div className="aq-list">{remaining.map(r=><label key={r.id}>
            <input type="checkbox" checked={!omitted.has(r.id)} onChange={()=>setOmitted(toggle(omitted,r.id))}/>
            {r.display_name || ('dataset' in r?r.dataset.name:r.id)}</label>)}</div>
        </details>}
        {fresh.length>0 && remaining.length>0 && <p className="aq-notice">将授权本项目使用 {fresh.length} 个新区域作为样本，默认每个区域是一件独立实物。同一实物请改为相同编号，测试样品请取消勾选。</p>}
        {authorized && <p>新样本授权已保存，可在「项目参考谱」中管理。</p>}
        </>}
        {skipped && <p>已跳过　{skipped}</p>}
      </fieldset>}
    {error && <p className="aq-alert" role="alert">{folderApplied && '目录类别已关联，候选任务尚未确认启动。可在数据页撤销目录关联。'}{error}</p>}
    <footer>
      <button disabled={!!step} onClick={close}>取消</button>
      {(byFolder || remaining.length>0) && <button className="annotation-primary" disabled={!canStart} onClick={start}>
        {step || (byFolder ? '开始按目录标注 '+folderScope?.cube_ids.length+' 张' :
          (fresh.length?'确认授权并标注':'开始标注')+' '+targets.length+' 张')}</button>}
    </footer>
  </dialog>;
}
