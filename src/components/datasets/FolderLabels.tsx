import { useEffect, useRef, useState } from 'react';
import { annotations } from '../annotation/api.ts';
import { describeAnnotationError, type FolderContext, type FolderRule, type ImportTreeScope, type TreePreview } from '../annotation/types.ts';
import './folder-labels.css';

type Props = {
  project: string; ids: string[]; scope: string; close():void; changed(message:string):void;
};
type Plan = { request:ImportTreeScope; result:TreePreview };

export default function FolderLabels({project,ids,scope,close,changed}:Props) {
  const dialog = useRef<HTMLDialogElement>(null);
  const [context,setContext] = useState<FolderContext>();
  const [root,setRoot] = useState('');
  const [depth,setDepth] = useState(0);
  const [prefill,setPrefill] = useState(false);
  const [rules,setRules] = useState<FolderRule[]>([]);
  const [plan,setPlan] = useState<Plan>();
  const [busy,setBusy] = useState(true);
  const [error,setError] = useState('');
  const [undoId,setUndoId] = useState('');
  const [receipt,setReceipt] = useState('');
  const [changedScope,setChangedScope] = useState(false);
  const first = useRef({project,ids,scope}).current;
  const sequence = useRef(0);
  const stale = first.project!==project || first.scope!==scope || JSON.stringify(first.ids)!==JSON.stringify(ids);
  const limited = !ids.length || ids.length>1000;
  const makeRequest = (path=root,level=depth,rows=rules):ImportTreeScope => ({
    project_id:project,root:path,cube_ids:ids,...(level?{depth:level}:{}),rules:rows,mode:prefill?'prefill':'image',
  });
  const current = plan && !changedScope && !stale && JSON.stringify(plan.request)===JSON.stringify(makeRequest());
  const rows = plan?.result.candidates ?? [];
  const conflicts = rows.filter(r=>r.conflict).length;
  const newCount = new Set(rows.filter(r=>!r.reason && !r.conflict && !r.reuse).map(r=>r.code)).size;
  const enabled = current && plan.result.matched>0 && !conflicts && (!prefill || rows.some(r=>r.same_class));
  async function scan(request:ImportTreeScope) {
    const n=++sequence.current;
    setBusy(true); setError(''); setChangedScope(true);
    try {
      const result=await annotations.importTreePreview(request);
      if(n===sequence.current){setPlan({request,result});setChangedScope(false);}
    } catch(e){if(n===sequence.current)setError(describeAnnotationError(e));}
    finally {if(n===sequence.current)setBusy(false);}
  }
  useEffect(()=>{
    const el=dialog.current!;
    el.showModal();
    const n=++sequence.current;
    void annotations.folderContext(project).then(value=>{
      if(n!==sequence.current)return;
      setContext(value);
      const path=value.roots[0]??'';
      setRoot(path);
      if(path && !limited)void scan(makeRequest(path));
      else setBusy(false);
    }).catch(e=>{if(n===sequence.current){setError(describeAnnotationError(e));setBusy(false);}});
    return ()=>{sequence.current++;el.close();};
  },[]);
  function edit(directory:string,fields:Omit<FolderRule,'directory'>) {
    const next=rules.filter(r=>r.directory!==directory);
    if(Object.keys(fields).length)next.push({directory,...fields});
    setRules(next);setChangedScope(true);
  }
  function reset(path:string,level:number) {
    setRoot(path);setDepth(level);setRules([]);setPlan(undefined);
    void scan(makeRequest(path,level,[]));
  }
  async function submit() {
    if(!plan || !enabled || busy)return;
    setBusy(true);setError('');
    try {
      const result=await annotations.importTreeApply({...plan.request,preview_token:plan.result.preview_token});
      const note='已新增 '+result.created_samples+' 条图片关联，已有 '+result.skipped+' 条，新建 '+result.created_labels+' 个类别。'
        +(result.authorized?'已授权 '+result.authorized+' 张图预填。请在标注工作台核查，缺少区域时可开始自动标注或手动绘制。':'图片类别仅用于筛选和检索。');
      changed(note);close();
    } catch(e){setError(describeAnnotationError(e));setChangedScope(true);}
    finally{setBusy(false);}
  }
  async function undo(){
    if(!undoId || busy)return;
    setBusy(true);setError('');
    try{
      const result=await annotations.folderUndo(project,undoId);
      const note='撤销 '+result.removed+' 条关联，跳过 '+result.skipped.length+' 条。'+
        [...new Set(result.skipped.map(x=>x.reason))].join('、')+' 人工核查和标注保留。';
      setReceipt(note);changed(note);
      setContext(old=>old && {...old,batches:old.batches.map(b=>b.batch_id===undoId?{...b,undone:true}:b)});
      setUndoId('');setChangedScope(true);
    }catch(e){setError(describeAnnotationError(e));}
    finally{setBusy(false);}
  }
  return <dialog className="folder-labels" ref={dialog} aria-label="按文件夹赋类"
    onCancel={e=>{e.preventDefault();if(!busy)close();}}>
    <header><div><h2>按文件夹赋类</h2><small>{context?.project_name} · {scope} {ids.length} 张 · 只处理与根目录相交的登记图片</small></div>
      <button disabled={busy} onClick={close}>关闭</button></header>
    <main>
      {context && <details><summary>赋类记录 · {context.batches.length} 批</summary>
        {!context.batches.length && <p>暂无记录</p>}
        {context.batches.map(b=><div className="folder-batch" key={b.batch_id}>
          <span>{new Date(b.created_at).toLocaleString()} · {b.batch_id.slice(0,8)} · {b.mode==='expected'
            ? '仅预期类别 · 不授权预填' : '新增 '+b.created_samples+' · 授权预填 '+b.authorized}<code>{b.root}</code></span>
          {b.undone?'已撤销':undoId===b.batch_id?<><button onClick={()=>setUndoId('')}>返回</button>
            <button disabled={busy} onClick={undo}>确认撤销此批关联和预填</button></>:<button disabled={busy} onClick={()=>setUndoId(b.batch_id)}>撤销此批</button>}
        </div>)}</details>}
      {receipt && <p role="status">{receipt}</p>}
      {context && !context.roots.length && <p>当前项目没有可用的登记目录。</p>}
      {limited && <p>请选择 1 到 1000 张图片。可以按名称或路径筛选后再操作。</p>}
      {stale && <p role="alert">项目、筛选或勾选范围已变化，请关闭后重新预览。</p>}
      {root && !limited && <fieldset disabled={busy||stale}>
        <div className="folder-config">
          <label>已登记根目录<select value={root} onChange={e=>reset(e.target.value,0)}>
            {context?.roots.map(p=><option key={p}>{p}</option>)}</select></label>
          <label>类别层级<select value={depth} onChange={e=>reset(root,Number(e.target.value))}>
            <option value={0}>自动推荐{plan?' · 第 '+plan.result.depth+' 层':''}</option>
            {Array.from({length:10},(_,i)=><option key={i} value={i+1}>第 {i+1} 层</option>)}</select></label>
        </div>
        <div className="folder-mode">{['只设置图片类别','为候选区域预填类别'].map((v,i)=><label key={v}>
          <input type="radio" name="folder-mode" checked={prefill===!!i} onChange={()=>{
            setPrefill(!!i);setChangedScope(true);setRules(rules.map(({same_class,...r})=>r));
          }}/>{v}</label>)}</div>
        <p>{prefill?'仅为逐行确认同类的目录授权预填。混合图与风险项请逐个判断，缺少候选时可在标注工作台自动生成或手动绘制。':'图片类别仅供筛选和检索，不生成区域。'} 已有关联保留，正式标注仍需人工核查并确认保存。</p>
        {plan && <>
          <strong>{current?'本次预览':'上次预览'} · 匹配 {plan.result.matched} 张 · 拟建 {newCount} 类 · 冲突 {conflicts} 项 · 范围外或不可用 {plan.result.skipped.length} 张</strong>
          {plan.result.skipped.length>0 && <details><summary>查看跳过项</summary>{plan.result.skipped.map(s=><div key={s.cube_id}>{s.name} · {s.reason}</div>)}</details>}
          {plan.result.changes.length>0 && <details open><summary>与上次赋类有差异 · {plan.result.changes.length} 张</summary>
            {plan.result.changes.map(d=><p key={d.cube_id}>{d.before} → {d.after} · {d.previous_label} → {d.next_label||'跳过'} {d.source_changed?'· 源内容变化':''}</p>)}</details>}
          <table><thead><tr><th>相对目录 / 张数</th><th>类别映射</th><th>预览结果</th>{prefill && <th>每张图的目标同类</th>}</tr></thead>
            <tbody>{rows.map(row=>{
              const key=row.directory;
              const rule=rules.find(r=>r.directory===key);
              const value=rule?.exclude?'skip':rule?.label_id??(rule?.name!==undefined?'name':'');
              return <tr key={key}><td><b>{key}</b> · {row.sample_count} 张<small>{row.metadata.join(' / ')}</small></td>
                <td><select aria-label={'映射 '+key} disabled={!row.sample_count} value={value} onChange={e=>{
                  const v=e.target.value;
                  edit(key,v==='skip'?{exclude:true}:v==='name'?{name:row.name}:v?{label_id:v}:{});
                }}><option value="">按目录匹配</option><option value="skip">排除此目录</option><option value="name">指定名称…</option>
                  {context?.labels.map(l=><option key={l.id} value={l.id}>{l.name} · {l.code}</option>)}</select>
                  {value==='name' && <input aria-label={'类别名称 '+key} maxLength={128} value={rule?.name} onChange={e=>edit(key,{name:e.target.value})}/>}</td>
                <td>{row.conflict?<span role="alert">{row.conflict}</span>:row.reason || <><i style={{background:row.color_hex}}/>{row.reuse?'已有':'拟建'} {row.name} · {row.code}</>}
                  {!!row.other_labels && <small>{row.other_labels} 张已有其他材料标签</small>}</td>
                {prefill && <td>{row.prefill_allowed && !rule?.exclude?<label><input type="checkbox" checked={!!rule?.same_class}
                  onChange={e=>edit(key,{...rule,same_class:e.target.checked})}/>确认同类</label>:'仅提示或跳过'}</td>}</tr>;
            })}</tbody></table>
          {!rows.length && <p>没有匹配目录，请换一个登记根目录。</p>}
        </>}
      </fieldset>}
    </main>
    <footer>{busy?<span role="status">正在核对…</span>:error?<span role="alert">{error}</span>:
      changedScope?<span>设置已变化，请更新预览。</span>:<span>{prefill?'仅授权预填，仍需核查':'不会更改标注结果'}</span>}
      <button disabled={busy} onClick={close}>取消</button>
      <button disabled={busy||stale||limited||!root} onClick={()=>scan(makeRequest())}>更新预览</button>
      <button className="folder-apply" disabled={busy||!enabled} onClick={submit}>应用到 {plan?.result.matched??0} 张图片</button>
    </footer>
  </dialog>;
}
