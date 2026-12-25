import { useEffect, useRef, useState } from 'react';
import { readSummaries, type Summary } from '../annotation/overview';
import { displayName, type DatasetReference } from '../datasets/types';
import type { AssistantSession } from './useSession';

type Image = {id:string; name:string; label:string; classId:string; directory:string; directoryId:string; stamp:string};
type GroupBy = 'classId' | 'directoryId';

export function trainingImages(records: DatasetReference[], summaries: Summary[]): Image[] {
  const byId = new Map(summaries.map(row=>[row.cube_id,row]));
  return records.flatMap(record=>{
    const row=byId.get(record.id);
    if (!row?.available || row.status!=='saved' || row.dirty || row.needs_review || !row.folder) return [];
    return [{id:record.id,name:displayName(record),classId:row.folder.id,label:row.folder.name,
      directoryId:row.directory_ref,directory:row.directory,stamp:row.stamp}];
  });
}

async function readImages(records:DatasetReference[], signal:AbortSignal) {
  const summaries:Summary[]=[];
  for(let i=0;i<records.length;i+=200) {
    signal.throwIfAborted();
    summaries.push(...await readSummaries(records.slice(i,i+200).map(r=>r.id)));
  }
  if(summaries.length!==records.length) throw Error('图片清单发生变化');
  return trainingImages(records,summaries);
}

export function TrainingChoices({images, selected, setSelected}:{
  images:Image[]; selected:Set<string>; setSelected:(ids:Set<string>)=>void;
}) {
  const [by,setBy]=useState<GroupBy>('classId');
  const groups=new Map<string,Image[]>();
  for(const image of images) {
    const id=image[by];
    if(!groups.has(id)) groups.set(id,[]);
    groups.get(id)!.push(image);
  }
  function toggle(rows:Image[], include:boolean) {
    const next=new Set(selected);
    for(const row of rows) include?next.add(row.id):next.delete(row.id);
    setSelected(next);
  }
  return <>
    <div className="training-toolbar">
      <button type="button" aria-pressed={by==='classId'} onClick={()=>setBy('classId')}>按类别</button>
      <button type="button" aria-pressed={by==='directoryId'} onClick={()=>setBy('directoryId')}>按文件夹</button>
      <button type="button" onClick={()=>toggle(images, selected.size!==images.length)}>
        {selected.size===images.length?'清空选择':'全选可用图片'}</button>
    </div>
    <div className="training-groups">{Array.from(groups,([id,items])=>{
      const title=by==='classId'?items[0].label:items[0].directory;
      const count=items.filter(item=>selected.has(item.id)).length;
      return <div key={by+id} className="training-group">
        <input type="checkbox" aria-label={'选择整组 '+title} checked={count===items.length}
          ref={el=>{if(el)el.indeterminate=count>0&&count<items.length;}}
          onChange={e=>toggle(items,e.target.checked)}/>
        <details><summary>{title}<span>{count} / {items.length} 张</span></summary>
          {items.map(item=><label key={item.id}>
            <input type="checkbox" checked={selected.has(item.id)} onChange={e=>toggle([item],e.target.checked)}/>
            {item.name}<small>{by==='classId'?item.directory:item.label}</small>
          </label>)}
        </details>
      </div>;
    })}</div>
  </>;
}

export default function TrainingSelection({session,onClose,hasInput}:{session:AssistantSession;onClose:()=>void;hasInput:boolean}) {
  const dialog=useRef<HTMLDialogElement>(null);
  const loading=useRef<AbortController|null>(null);
  const [images,setImages]=useState<Image[]>();
  const [error,setError]=useState('');
  const [selected,setSelected]=useState(new Set<string>());
  const [checking,setChecking]=useState(false);
  const {records,catalogPhase}=session;
  const fresh=!!session.active?.workflow_state?.training_draft;
  useEffect(()=>{dialog.current?.showModal();},[]);
  useEffect(()=>{
    const controller=new AbortController();
    loading.current=controller;
    const {signal}=controller;
    setImages(undefined);
    setChecking(false);
    setSelected(new Set());
    setError(catalogPhase==='error'?'项目图片加载失败，请刷新后重试。':'');
    if(catalogPhase==='ready') readImages(records,signal).then(rows=>{
      if(!signal.aborted) setImages(rows);
    }).catch(()=>{if(!signal.aborted)setError('读取标注状态失败，请关闭后重试。');});
    return ()=>controller.abort();
  },[records,catalogPhase]);
  const chosen=images?.filter(item=>selected.has(item.id))??[];
  const classes=new Set(chosen.map(item=>item.classId)).size;
  const invalid=classes<2||chosen.length>1000||!session.canSend||!!session.state.pending||(fresh&&hasInput);
  async function apply() {
    const signal=loading.current?.signal;
    if(invalid||checking||!signal||signal.aborted)return;
    setChecking(true);
    try {
      const current=await readImages(records.filter(row=>selected.has(row.id)),signal);
      if(signal.aborted||!dialog.current?.open)return;
      if(current.length!==chosen.length||chosen.some((item,i)=>current[i].stamp!==item.stamp)) {
        setError('所选图片或标注已变化，请关闭后重新选择。');
        return;
      }
      onClose();
      void session.prepareSelection(chosen.map(row=>row.id),fresh);
    } catch {if(!signal.aborted)setError('核对原标注失败，请关闭后重试。');}
    finally {if(!signal.aborted)setChecking(false);}
  }
  return <dialog ref={dialog} className="training-selection" aria-label="选择训练数据" onCancel={onClose}>
    <h3>选择训练数据</h3>
    <p>展开分组可逐张选择。只用已保存的标注，不改动原图和标注。</p>
    {error?<p role="alert">{error}</p>:!images?<p role="status">正在核对标注…</p>:!images.length?
      <p>暂无可用图片，请先导入图片并保存标注。</p>:<>
      <div inert={checking}><TrainingChoices images={images} selected={selected} setSelected={setSelected}/></div>
      <p>已选 {chosen.length} 张 · {classes} 个类别
        {classes<2?' · 至少选择两个类别':chosen.length>1000?' · 单次最多 1000 张':classes===2?' · 二分类':' · 多分类'}
        {records.length>images.length&&` · 已隐藏 ${records.length-images.length} 张未就绪图片`}</p>
      {fresh&&<p>当前对话已有训练方案，新方案将在同项目的新对话中建立。{hasInput&&'请先处理输入框里的内容或附件，以免丢失。'}</p>}
    </>}
    <footer><button type="button" onClick={onClose}>取消</button>
      <button type="button" disabled={invalid||!!error||checking} onClick={()=>void apply()}>
        {checking?'核对中…':fresh?'新对话建方案':'建立训练方案'}</button></footer>
  </dialog>;
}
