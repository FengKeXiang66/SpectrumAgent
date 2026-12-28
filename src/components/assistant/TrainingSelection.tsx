import { useEffect, useRef, useState } from 'react';
import { readSummaries, type Summary } from '../annotation/overview';
import { displayName, type DatasetReference } from '../datasets/types';
import type { SendAction } from './ui-actions';
import type { AssistantSession } from './useSession';

const roleNames = {train:'训练',test:'测试',inference:'仅推理'};
type Role = keyof typeof roleNames;
export type RoleItem = {number:number;name:string;label:string;role:Role;fixed:boolean};
export type RoleChanges = Record<number,Role>;

export function updateRole(changes:RoleChanges,row:RoleItem,role:Role):RoleChanges {
  if(row.fixed)return changes;
  const next={...changes};
  if(role===row.role)delete next[row.number];
  else next[row.number]=role;
  return next;
}

export function ImageRoles({items, revision, send, disabled, changes={}, onChange}:{
  items:RoleItem[]; revision:number; send:SendAction; disabled:boolean;
  changes:RoleChanges; onChange:(next:RoleChanges)=>void;
}) {
  const selected=(row:RoleItem)=>changes[row.number]??row.role;
  const numbers=(role:Role)=>items.filter(row=>selected(row)===role).map(row=>row.number);
  const train=numbers('train'),test=numbers('test'),inference=numbers('inference');
  const dirty=Object.keys(changes).length>0;
  return <details className="draft-details image-roles">
    <summary>设置图片用途{dirty?'（待应用）':''} · 训练 {train.length} / 测试 {test.length} / 仅推理 {inference.length}</summary>
    <p>仅推理图片不参与本方案体检、寻优、训练或测试。模型归档后可直接用这些原图建推理方案。</p>
    {items.some(row=>row.fixed)&&<p>归档预留图片已锁定。如需将其用于训练，请另选图片建新方案。</p>}
    <div className="image-role-list">
      {items.map(row=><div key={row.number}>
        <span>#{row.number} · {row.name}<small>{row.label}</small></span>
        <div role="group" aria-label={'第 '+row.number+' 张用途'}>
          {(Object.keys(roleNames) as Role[]).map(role=><button type="button" key={role}
            disabled={disabled||row.fixed} aria-pressed={selected(row)===role}
            onClick={()=>onChange(updateRole(changes,row,role))}>{roleNames[role]}</button>)}
        </div>
      </div>)}
    </div>
    <div className="work-actions">
      <button type="button" disabled={!dirty||disabled} onClick={()=>onChange({})}>重置选择</button>
      <button type="button" disabled={!dirty||disabled||!train.length} onClick={()=>send({
        kind:'workspace_image_roles',revision,test_numbers:test,inference_numbers:inference
      })}>应用图片用途</button>
      {!train.length&&<small>请保留训练图片</small>}
    </div>
  </details>;
}

type Image = {id:string; name:string; label:string; classId:string; directory:string; directoryId:string; stamp:string};
type GroupBy = 'classId' | 'directoryId';

export function savedAnnotation(row:Summary){
  return row.status==='saved'&&!row.dirty&&!row.needs_review;
}

export function trainingImages(records: DatasetReference[], summaries: Summary[]): Image[] {
  const byId = new Map(summaries.map(row=>[row.cube_id,row]));
  return records.flatMap(record=>{
    const row=byId.get(record.id);
    if (!row?.available || row.training_issue || !savedAnnotation(row) || !row.folder) return [];
    return [{id:record.id,name:displayName(record),classId:row.folder.id,label:row.folder.name,
      directoryId:row.directory_ref,directory:row.directory,stamp:row.stamp}];
  });
}

export async function readImageSummaries(records:readonly {id:string}[], signal:AbortSignal, checkTraining=false) {
  const summaries:Summary[]=[];
  for(let i=0;i<records.length;i+=200) {
    signal.throwIfAborted();
    summaries.push(...await readSummaries(records.slice(i,i+200).map(r=>r.id),checkTraining));
  }
  if(summaries.length!==records.length) throw Error('图片清单发生变化');
  const ids=new Set(summaries.map(row=>row.cube_id));
  if(records.some(row=>!ids.has(row.id)))throw Error('图片清单发生变化');
  return summaries;
}

async function readImages(records:DatasetReference[],signal:AbortSignal){
  const summaries=await readImageSummaries(records,signal,true);
  const byId=new Map(summaries.map(row=>[row.cube_id,row]));
  if(byId.size!==records.length||records.some(r=>!byId.has(r.id))) throw Error('图片清单发生变化');
  const images=trainingImages(records,summaries);
  const usable=new Set(images.map(r=>r.id));
  const excluded=records.filter(r=>!usable.has(r.id)).map(r=>{
    const row=byId.get(r.id)!;
    return {id:r.id,name:displayName(r),directory:row.directory,reason:row.training_issue||'标注或来源未就绪'};
  });
  return {images,excluded};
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

export default function TrainingSelection({session,onClose}:{session:AssistantSession;onClose:()=>void}) {
  const dialog=useRef<HTMLDialogElement>(null);
  const loading=useRef<AbortController|null>(null);
  const [inventory,setInventory]=useState<Awaited<ReturnType<typeof readImages>>>();
  const {images,excluded=[]}=inventory??{};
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
    setInventory(undefined);
    setChecking(false);
    setSelected(new Set());
    setError(catalogPhase==='error'?'项目图片加载失败，请刷新后重试。':'');
    if(catalogPhase==='ready') readImages(records,signal).then(rows=>{
      if(!signal.aborted) setInventory(rows);
    }).catch(()=>{if(!signal.aborted)setError('读取标注状态失败，请关闭后重试。');});
    return ()=>controller.abort();
  },[records,catalogPhase]);
  const chosen=images?.filter(item=>selected.has(item.id))??[];
  const classes=new Set(chosen.map(item=>item.classId)).size;
  const invalid=classes<2||chosen.length>1000||!session.canSend||!!session.state.pending;
  async function apply() {
    const signal=loading.current?.signal;
    if(invalid||checking||!signal||signal.aborted)return;
    setChecking(true);
    try {
      const {images:current}=await readImages(records.filter(row=>selected.has(row.id)),signal);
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
    <p>展开分组可逐张选择。直接用已保存区域建立方案，无需导出表格。核对方案后再开始训练。</p>
    {error?<p role="alert">{error}</p>:!images?<p role="status">正在核对标注…</p>:<>
      {excluded.length>0&&<details><summary>项目共 {records.length} 张 · 可用 {images.length} 张 · 查看排除的 {excluded.length} 张</summary>
        <div className="training-groups">{excluded.map(row=><p key={row.id}>{row.directory} / {row.name} · {row.reason}</p>)}</div>
      </details>}
      {images.length?<div inert={checking}><TrainingChoices images={images} selected={selected} setSelected={setSelected}/></div>
        :<p>暂无可用图片，请先核对来源并保存标注。</p>}
      <p>已选 {chosen.length} 张 · {classes} 个类别
        {classes<2?' · 至少选择两个类别':chosen.length>1000?' · 单次最多 1000 张':classes===2?' · 二分类':' · 多分类'}
      </p>
      {fresh&&<p>当前对话已有训练方案，新方案将在同项目的新对话中建立。原对话草稿将保留。</p>}
    </>}
    <footer><button type="button" onClick={onClose}>取消</button>
      <button type="button" disabled={invalid||!!error||checking} onClick={()=>void apply()}>
        {checking?'核对中…':fresh?'新对话建方案':'建立训练方案'}</button></footer>
  </dialog>;
}
