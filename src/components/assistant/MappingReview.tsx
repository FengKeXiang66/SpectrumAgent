import { useEffect, useRef, useState, type ReactNode } from 'react';
import { annotations } from '../annotation/api.ts';
import { describeAnnotationError, type Label, type MappingDiscovery, type MappingOverride,
  type MappingPlan, type MappingPreview, type MappingReceipt, type MappingRule } from '../annotation/types.ts';
import './mapping-review.css';

type Props = { session:string; project:string; intake:string; disabled:boolean; labels:Label[];
  onReviewRequired?():void;
  message?(text:string):void;
  legacy:ReactNode; writing(value:boolean):void; refresh():Promise<void> };
const reasons:Record<string,string> = {mapped:'已匹配',unmatched:'未匹配',missing:'空值或未知',multiple:'多值',
  conflict:'冲突',excluded:'已排除',invalid:'名称无效',uncertain:'名称待核对',protected:'人工设置已失效',duplicate:'重复编码',
  changed:'预期变更',corrected:'人工设置变更'};
const methods:Record<MappingRule['method'],string> = {full:'完整名称',split:'按分隔符拆分',prefix:'前几位',suffix:'后几位',regex:'受限正则'};
const parts = (text:string)=>text.split(/[、，,\n]/).map(s=>s.trim()).filter(Boolean);

export default function MappingReview({session,project,intake,disabled,labels,legacy,writing,refresh,message,onReviewRequired}:Props) {
  const scope = {project_id:project,session_id:session,intake_id:intake};
  const [discovery,setDiscovery] = useState<MappingDiscovery>();
  const [preview,setPreview] = useState<MappingPreview>();
  const [draft,setDraft] = useState<MappingPlan>();
  const [receipt,setReceipt] = useState<MappingReceipt>();
  const [error,setError] = useState('');
  const [busy,setBusy] = useState(true);
  const [dirty,setDirty] = useState(false);
  const [page,setPage] = useState(0);
  const [status,setStatus] = useState('');
  const [editing,setEditing] = useState(false);
  const [details,setDetails] = useState(false);
  const [undo,setUndo] = useState(false);
  const [allowChanges,setAllowChanges] = useState(false);
  const [basisNotice,setBasisNotice] = useState('');
  const drafts = useRef(new Map<string,MappingPlan>());
  const sequence = useRef(0);
  const saving = useRef(false);
  const retiring = useRef<Promise<boolean>|null>(null);

  async function load(query?:{action:'suggest';table?:string;sheet?:string}|{action:'preview';plan?:MappingPlan},
                      nextPage=0, filter='') {
    const seq = ++sequence.current;
    setBusy(true); setError(''); setDirty(true);
    try {
      const prior=query && !receipt ? preview?.preview_token : undefined;
      if(retiring.current && !await retiring.current)throw new Error('请重新打开当前映射');
      if(!query) {
        const info = await annotations.folderMapping({...scope,action:'discover'});
        if(seq!==sequence.current)return;
        setDiscovery(info); setReceipt(info.receipt??undefined); setPreview(undefined); setDraft(undefined);
        if(info.changed)onReviewRequired?.();
        if(info.receipt || (!info.tables.length && !info.suggested && !info.active))return;
        query = {action:'preview'};
      }
      const expected=prior?{preview_token:prior}:{};
      let data = await annotations.folderMapping(query.action==='suggest' ? {...scope,...query,...expected} :
        {...scope,...query,...expected,page:nextPage,status:filter});
      retiring.current=null;
      if(seq!==sequence.current)return;
      const old = preview?.plan;
      if(data.stats.detached || data.stats.basis_changed || old && old.basis!==data.plan.basis ||
          query.action==='preview' && query.plan?.basis==='') {
        const previous = drafts.current.get(data.plan.basis);
        if(previous && !data.stats.detached && !data.stats.basis_changed) {
          data = await annotations.folderMapping({...scope,action:'preview',plan:previous,preview_token:data.preview_token});
          if(seq!==sequence.current)return;
          nextPage=0; filter='';
        }
        setBasisNotice(previous && data.plan.basis===previous.basis
          ? '已恢复此分类依据的编辑记录，请核对人工改类和排除项。'
          : '分类依据、来源或范围已变化。旧改类、合并及排除规则未沿用，请核对需要重新排除的图片。');
      } else if(data.stats.review_required && !basisNotice) {
        setBasisNotice('旧人工设置可能未沿用，请核对改类及排除项。');
      }
      drafts.current.set(data.plan.basis,data.plan);
      setPreview(data); setDraft(data.plan); setDirty(false); setPage(nextPage); setStatus(filter); setAllowChanges(false);
      onReviewRequired?.();
      setReceipt(undefined);
    } catch(reason) {
      if(seq===sequence.current){setError(describeAnnotationError(reason));onReviewRequired?.();}
    } finally { if(seq===sequence.current)setBusy(false); }
  }
  useEffect(()=>{
    drafts.current.clear(); setBasisNotice(''); setAllowChanges(false);
    void load();
    return ()=>{sequence.current++;};
  },[project,session,intake]);

  async function save(revert=false) {
    if(saving.current || busy || disabled || (!revert && (dirty || !preview ||
      ((preview.stats.corrections || preview.stats.review_required || basisNotice) && !allowChanges))))return;
    saving.current=true; writing(true); setBusy(true); setError('');
    const seq=++sequence.current;
    try {
      if(revert && receipt) {
        await annotations.folderUndo(project,receipt.batch_id);
        if(seq===sequence.current){drafts.current.clear();setBasisNotice('');setUndo(false); await load();}
      } else if(preview) {
        const result=await annotations.folderMapping({...scope,action:'apply',plan:preview.plan,
          preview_token:preview.preview_token,confirm_changes:allowChanges});
        if(seq===sequence.current){drafts.current.clear();setBasisNotice('');setReceipt(result);setDetails(false);setEditing(false);setUndo(false);
          setDiscovery(old=>old && {...old,changed:false,active:true});}
      }
      if(seq===sequence.current)await refresh();
    } catch(reason) {
      if(seq===sequence.current){setError(describeAnnotationError(reason));setDirty(true);}
    } finally {
      if(seq===sequence.current)setBusy(false);
      saving.current=false; writing(false);
    }
  }

  const plan=preview?.plan;
  const inspect=preview?.inspection;
  const stats=preview?.stats;
  const switchBasis=(base:MappingPlan,patch:Partial<MappingPlan>):MappingPlan=>({
    ...base,...patch,basis:'',overrides:[],merge:[],keep:[],unresolved:'review',
  });
  const update=(patch:Partial<MappingPlan>)=>{
    if(!draft)return;
    if(!dirty && preview && !retiring.current){
      retiring.current=annotations.folderMapping({...scope,action:'edit',preview_token:preview.preview_token})
        .then(()=>true).catch(reason=>{setError(describeAnnotationError(reason));return false;});
    }
    setDirty(true);setAllowChanges(false);
    const changed=Object.keys(patch).some(key=>['key','target','header','height','rule','normalize'].includes(key));
    setDraft(changed?switchBasis(draft,patch):{...draft,...patch});
  };
  const changeRule=(patch:Partial<MappingRule>)=>{if(draft)update({rule:{...draft.rule,...patch}});};
  const change=(ref:string,value?:Omit<MappingOverride,'ref'|'basis'>)=>{
    if(!plan)return;
    const overrides=plan.overrides.filter(o=>o.ref!==ref);
    overrides.push({ref,basis:plan.basis,...(value??{reset:true})});
    void load({action:'preview',plan:{...plan,overrides}},status?0:page,status);
  };
  const showLegacy=discovery && !discovery.active && !discovery.tables.length && !preview && !receipt;
  const selected=inspect?.fields.find(f=>f.column===plan?.target)?.name;
  const tables=preview?.tables??discovery?.tables??[];
  return <section className="intake-mapping" aria-label="设置预期类别" onKeyDown={event=>event.stopPropagation()}>
    {showLegacy && legacy}
    {discovery?.changed && <p role="alert">上次确认后来源或标签已变化，请重新核对。</p>}
    {busy && <p role="status">{saving.current?'正在保存设置…':'正在核对本批来源…'}
      {!saving.current && <button onClick={()=>{sequence.current++;setBusy(false);setError('已停止预览。');}}>取消</button>}</p>}
    {error && <p role="alert">{error} <button disabled={disabled||busy} onClick={()=>void load()}>刷新</button>
      {message && <button disabled={disabled||busy} onClick={()=>message('选择整个导入批次')}>重新选择整个导入批次</button>}</p>}
    <fieldset disabled={disabled||busy}>
      {receipt ? <>
        <strong>{receipt.expected ? '已设置预期类别 '+receipt.expected+' 张' +
          (receipt.skipped ? ' · 未分类 '+receipt.skipped+' 张' : '') : '本批尚未设置预期类别'}</strong>
        <div className="work-actions">
          <button onClick={()=>{setDetails(true);void load({action:'preview'});}}>调整分类</button>
          <button onClick={()=>setUndo(!undo)}>{undo?'取消撤销':'撤销分类'}</button>
          {undo && <button onClick={()=>void save(true)}>确认撤销预期，保留标签和标注</button>}
        </div>
      </> : <>
        {!preview && !busy && <div className="work-actions">
          {!!tables.length && <select aria-label="选择其他对应表" value="" onChange={e=>void load({action:'suggest',table:e.target.value})}>
            <option value="" disabled>选择其他对应表</option>
            {tables.map(t=><option key={t.ref} value={t.ref}>{t.name}</option>)}</select>}
          {!tables.length && <button onClick={()=>{setEditing(true);void load({action:'suggest',table:''});}}>按目录或文件名设置预期</button>}
        </div>}
        {preview && stats && plan && draft && <>
          {(!message || plan.table || plan.rule.source==='file') &&
            <strong>按{selected || (plan.rule.source==='file'?'文件名':'文件夹名称')}分类</strong>}
          {plan.table && <p>对应表 {tables.find(t=>t.ref===plan.table)?.name}</p>}
          {inspect && <div className="work-actions">{inspect.fields.filter(f=>f.column!==plan.key && ['material','category'].includes(f.role)).map(f=>
            <button key={f.column} aria-pressed={plan.target===f.column} disabled={dirty||plan.target===f.column}
              onClick={()=>void load({action:'preview',plan:switchBasis(plan,{target:f.column})})}>按{f.name}</button>)}</div>}
          {dirty && <p role="alert">规则已更改或预览已失效，请重新预览后确认。</p>}
          {!stats.matched && <p role="status">没有匹配的标签，请调整分类方式。</p>}
          <div className="mapping-counts">{preview.categories.slice(0,10).map(c=><span key={c.name} className="mapping-chip">
            <strong className="mapping-chip-name">{c.name}</strong>
            <span className="mapping-chip-count">{c.count} 张</span>
            <em className={c.reuse?'mapping-chip-badge is-reuse':'mapping-chip-badge is-new'}>{c.reuse?'复用':'新建'}</em>
          </span>)}</div>
          {preview.categories.length>10 && <details className="mapping-more"><summary>展开其余 {preview.categories.length-10} 个类别</summary>
            <div className="mapping-counts">{preview.categories.slice(10).map(c=><span key={c.name} className="mapping-chip">
              <strong className="mapping-chip-name">{c.name}</strong>
              <span className="mapping-chip-count">{c.count} 张</span>
              <em className={c.reuse?'mapping-chip-badge is-reuse':'mapping-chip-badge is-new'}>{c.reuse?'复用':'新建'}</em>
            </span>)}</div></details>}
          {!!stats.matched && <p className="mapping-summary">{stats.matched} 张将设置预期类别{stats.pending>0 && '，另有 '+stats.pending+' 张待核对'}。不会改动区域标注。</p>}
          <small>{Object.entries(stats.counts).filter(([k])=>k!=='mapped').map(([k,n])=>reasons[k]+' '+n+' 张').join(' · ')}</small>
          {plan.table && (stats.duplicates>0 || stats.missing_keys>0) && <p>重复编码 {stats.duplicates} 个，其中冲突 {stats.conflicts} 个。缺少编码 {stats.missing_keys} 行。</p>}
          {plan.unresolved==='skip' && <small>不确定的图片暂时跳过赋类。</small>}
          {!!stats.changes && <small>将更新 {stats.changes} 张图片的分类。</small>}
          {basisNotice && <p role="alert">{basisNotice}</p>}
          {(!!stats.corrections || stats.review_required || !!basisNotice) && <label><input type="checkbox" checked={allowChanges}
            onChange={e=>setAllowChanges(e.target.checked)}/>已核对改类和排除项{stats.corrections>0 && `，同意修改其中 ${stats.corrections} 张的人工设置或跳过规则`}</label>}
          <div className="work-actions mapping-actions">
            {(stats.matched>0 || plan.unresolved==='skip' || !!stats.counts.excluded) &&
              <button className="draft-primary" data-chat-step={stats.matched>0&&message&&preview.review_ref&&!allowChanges&&!editing&&!stats.pending?'labels':undefined}
                disabled={dirty || ((!!stats.corrections || stats.review_required || !!basisNotice) && !allowChanges)}
                onClick={()=>message && preview.review_ref && !allowChanges
                  ? message('确认设置标签 #'+preview.review_ref) : void save()}>{stats.matched?'确认设置标签':'确认跳过'}</button>}
            <button aria-expanded={details} onClick={()=>setDetails(!details)}>查看映射详情</button>
            {message && stats.pending>0 && <button disabled={dirty} onClick={()=>message('查看异常')}>查看异常</button>}
            <button aria-expanded={editing} onClick={()=>setEditing(!editing)}>调整分类方式</button>
            {message && <button disabled={dirty} onClick={()=>message('取消当前方案 #'+preview.review_ref)}>取消方案</button>}
          </div>
          {editing && <div className="mapping-editor">
            <label>来源<select value={plan.table} onChange={e=>void load({action:'suggest',table:e.target.value})}>
              <option value="">目录或文件名</option>
              {tables.map(t=><option key={t.ref} value={t.ref}>{t.name}</option>)}</select></label>
            {inspect && <>
              <label>工作表<select value={plan.sheet} onChange={e=>void load({action:'suggest',table:plan.table,sheet:e.target.value})}>
                {inspect.sheets.map(s=><option key={s}>{s}</option>)}</select></label>
              {(['key','target'] as const).map(k=><label key={k}>{k==='key'?'匹配列':'分类依据'}
                <select value={draft[k]} onChange={e=>update({[k]:Number(e.target.value)})}>
                  {inspect.fields.map(f=><option key={f.column} value={f.column}>{f.column} · {f.name}</option>)}</select></label>)}
            </>}
            <details><summary>表头、名称提取与合并规则</summary>
              {inspect && <>
                <small>候选表头行 {inspect.headers.join('、')}</small>
                <label>起始行<input type="number" min={1} value={draft.header} onChange={e=>update({header:Number(e.target.value)})}/></label>
                <label>表头行数<input type="number" min={1} max={8} value={draft.height} onChange={e=>update({height:Number(e.target.value)})}/></label>
                {inspect.samples.map(s=><p key={s.row}>{s.row} · {s.cells.join('　')}</p>)}
              </>}
              <label>提取自<select value={draft.rule.source} onChange={e=>changeRule({source:e.target.value as MappingRule['source']})}>
                <option value="directory">文件夹名称</option><option value="file">文件名</option></select></label>
              {draft.rule.source==='directory' && <label>目录层级（0 为最末级）<input type="number" min={0} max={10} value={draft.rule.level}
                onChange={e=>changeRule({level:Number(e.target.value)})}/></label>}
              <label>提取方式<select value={draft.rule.method} onChange={e=>changeRule({method:e.target.value as MappingRule['method']})}>
                {Object.entries(methods).map(([m,n])=><option key={m} value={m}>{n}</option>)}</select></label>
              {draft.rule.method==='split' && <>
                <label>分隔符<input value={draft.rule.separator} maxLength={8} onChange={e=>changeRule({separator:e.target.value})}/></label>
                <label>取第几段（0 为首段，-1 为末段）<input type="number" min={-20} max={19} value={draft.rule.index}
                  onChange={e=>changeRule({index:Number(e.target.value)})}/></label></>}
              {['prefix','suffix'].includes(draft.rule.method) && <label>字符数<input type="number" min={1} max={100} value={draft.rule.length}
                onChange={e=>changeRule({length:Number(e.target.value)})}/></label>}
              {draft.rule.method==='regex' && <label>单组字符，如 [0-9]+<input value={draft.rule.pattern} onChange={e=>changeRule({pattern:e.target.value})}/></label>}
              <label><input type="checkbox" checked={draft.normalize==='exact'} onChange={e=>update({normalize:e.target.checked?'exact':'nfkc_casefold'})}/>编码区分大小写及全半角</label>
              <label><input type="checkbox" checked={draft.unresolved==='skip'} onChange={e=>update({unresolved:e.target.checked?'skip':'review'})}/>不确定的图片暂时跳过赋类</label>
              <label>只保留（顿号分隔）<input key={preview.preview_token+draft.basis} defaultValue={draft.keep.join('、')} onChange={e=>update({keep:parts(e.target.value)})}/></label>
              {draft.merge.map((m,i)=><div key={i} className="work-actions">
                {(['raw','name'] as const).map(k=><input key={k} placeholder={k==='raw'?'原类别':'合并到'} value={m[k]} onChange={e=>
                  update({merge:draft.merge.map((v,j)=>j===i?{...v,[k]:e.target.value}:v)})}/>)}
                <button onClick={()=>update({merge:draft.merge.filter((_,j)=>j!==i)})}>移除</button></div>)}
              <button onClick={()=>update({merge:[...draft.merge,{raw:'',name:''}]})}>添加合并规则</button>
            </details>
            <button onClick={()=>void load({action:'preview',plan:draft})}>重新预览</button>
          </div>}
          {details && <fieldset disabled={dirty}>
            <label>显示<select value={status} onChange={e=>void load({action:'preview',plan},0,e.target.value)}>
              <option value="">全部记录</option>{Object.entries(reasons).map(([k,v])=><option key={k} value={k}>{v}</option>)}</select></label>
            {preview.rows.map(row=>{
              const file=preview.by_file;
              const ref=file?row.ref:row.group;
              return <div key={ref} className="mapping-line">
                <strong>{row.directory} · {row.group.slice(0,9)}{file?' · '+row.file:''} · {row.count} 张</strong>
                <p>{row.code} → {row.name || reasons[row.status]}{row.manual?' · 人工设置':''}</p>
                {row.previous && <small>上次设置　{reasons[row.previous]??row.previous}</small>}
                {!!row.records.length && <small>表中原值　{row.records.map(r=>r.row+' 行 '+(r.value||'空')).join('，')}</small>}
                <div className="work-actions">
                  <select aria-label="修改对应类别" value="" onChange={e=>{const v=e.target.value;
                    if(v==='reset')change(ref);else if(v==='restore')change(row.group);else if(v==='exclude')change(ref,{exclude:true});
                    else if(v==='directory')change(row.group,{exclude:true});else change(ref,{label_id:v});}}>
                    <option value="" disabled>修改或排除</option><option value="exclude">排除此项</option>
                    {file && <option value="directory">排除整个目录</option>}
                    {file && plan.overrides.some(o=>o.ref===row.group && !o.reset) && <option value="restore">取消目录覆盖</option>}
                    <option value="reset">恢复原规则</option>
                    {labels.filter(l=>!l.is_background).map(l=><option key={l.id} value={l.id}>{l.name}</option>)}
                  </select>
                  <form onSubmit={e=>{e.preventDefault();const name=String(new FormData(e.currentTarget).get('name')).trim();if(name)change(ref,{name});}}>
                    <input name="name" placeholder="指定类别名称" maxLength={100}/><button>指定</button>
                  </form>
                </div>
              </div>;
            })}
            <div className="work-actions">
              <button disabled={!page} onClick={()=>void load({action:'preview',plan},page-1,status)}>上一页</button>
              <small>第 {page+1} 页 · 共 {preview.row_count} 条</small>
              <button disabled={(page+1)*20>=preview.row_count} onClick={()=>void load({action:'preview',plan},page+1,status)}>下一页</button>
            </div>
          </fieldset>}
        </>}
      </>}
    </fieldset>
  </section>;
}
