import { useEffect, useState } from 'react';
import type { AnnotationAction, AnnotationOperation, ReferencePurpose } from './ui-actions';
import type { AnnotationCard } from './api';
import type { AssistantSession } from './useSession';

// The wire schema has a conditional radius. Enforce it at each button as well.
type ReviewAction = Exclude<AnnotationAction, {kind:'annotation_card'}>
  | {kind:'annotation_card'; card_ref:string; operation:Exclude<AnnotationOperation,'trim'>; declare?:boolean; radius?:never}
  | {kind:'annotation_card'; card_ref:string; operation:'trim'; radius:number; declare?:never};

const confirmation = {permission:'确认参考用途',freeze:'确认生成参考轮次',reuse:'确认使用参考轮次',
  labels:'确认创建标签',catalog:'',rounds:'',mapping:'',automatic:''};

const declaration = '确认参考实物编号真实，待处理图片中没有参考实物的重复采集';
const execute = {start:'确认开始自动标注',verify:'确认重新核验',resegment:'确认重新分割',retry:'确认重试'};

export default function AnnotationReviewCard({card,session}:{card:AnnotationCard;session:AssistantSession}) {
  const [page,setPage] = useState(0);
  const [samples,setSamples] = useState<string[]>([]);
  const [object,setObject] = useState('');
  const [batch,setBatch] = useState('');
  const [purpose,setPurpose] = useState<ReferencePurpose|''>('');
  const [declared,setDeclared] = useState(false);
  const [expired,setExpired] = useState(false);
  useEffect(()=>{
    if (card.remaining_ms===undefined) return;
    const timer=setTimeout(()=>setExpired(true),card.remaining_ms);
    return ()=>clearTimeout(timer);
  },[card.remaining_ms,card.review_ref]);
  const disabled = !session.canSend || !!session.state.pending;
  const send = (ui_action:ReviewAction)=>void session.request({ui_action});
  const card_ref = card.view_ref ?? card.review_ref;
  const browse = (operation:'catalog'|'rounds')=>send({kind:'annotation_catalog',operation});
  const act = (operation:Exclude<AnnotationOperation,'trim'>,declare=false)=>{
    if (card_ref) send({kind:'annotation_card',operation,card_ref,...(declare?{declare}:{})});
  };
  const adjustments = [['single','每张图只有一个主体'],['multiple','一张图可能有多个物体'],['interior','使用内部取样提纯'],
    ['samples','使用人工参考样本提纯'],['expected','使用已确认的图片类别'],['defaults','恢复默认设置']] as const;
  const lines = card.lines??[];
  const confirm = confirmation[card.kind];
  const catalog = card.kind==='catalog';
  if (card.kind==='automatic' && card.operation && card.review_ref) {
    if (expired || card.remaining_ms===0) return <p>{card.title}已过期，请重新预览。</p>;
    const action = execute[card.operation];
    const operation = card.operation;
    const cancel = <button onClick={()=>act('cancel_auto')}>取消</button>;
    const scope = <button onClick={()=>act('scope')}>修改范围</button>;
    const methods = <>
      <button className={card.guide?'draft-primary':undefined} data-chat-step={card.guide==='method'?'screen':undefined} onClick={()=>act('screen')}>自动筛选单波段阈值</button>
      <button onClick={()=>act('sam')}>SAM 自动选区</button>
      <button onClick={()=>act('interior')}>SAM + 内部提纯</button>
    </>;
    if (card.guide) return <fieldset className="draft-review" aria-label={card.title} disabled={disabled}>
      <p>{card.note}</p>
      <div className="work-actions">
        {card.mapping_intake_id && card.mapping_intake_id===session.active?.current_intake?.id &&
          <button className="draft-primary" onClick={()=>void session.request({ui_action:{
            kind:'intake_preview_folders',intake_id:card.mapping_intake_id!}})}>按文件夹绑定类别</button>}
        {card.guide==='scope' ? <>
          {session.active?.current_intake?.stage==='imported' &&
            <button className="draft-primary" data-chat-step="intake" onClick={()=>act('intake')}>本批全部</button>}
          {!!session.active?.annotation_brief?.selected && <button onClick={()=>act('chosen')}>已选图片</button>}
          <button onClick={()=>act('project')}>整个项目</button>
        </> : <>{!card.mapping_intake_id && methods}{scope}</>}
        {cancel}
      </div>
    </fieldset>;
    if (card.chat_method) return <fieldset className="draft-review" aria-label="核对自动标注方案" disabled={disabled}>
      <strong>{card.note}</strong>
      <p>{[lines[0],lines[1],lines.at(-1)].filter(Boolean).join(' · ')}</p>
      {!!card.issues?.length && <details open={card.blocked}><summary>查看跳过原因</summary>
        {card.issues.map((issue,i)=><p key={i}>{issue}</p>)}</details>}
      <div className="work-actions">
        <label>向内剪边 <select value={card.trim} onChange={e=>card_ref && send({kind:'annotation_card',operation:'trim',card_ref,radius:Number(e.target.value)})}>
          {Array.from({length:11},(_,n)=><option key={n} value={n}>{n?n+' 像素':'不剪边'}</option>)}
        </select></label>
        <label>最小区域 <select value={card.minimum} onChange={e=>void session.request({content:'最小区域 '+e.target.value+' 像素'})}>
          {[...new Set([4,8,16,32,64,128,256,card.minimum??16])].sort((a,b)=>a-b)
            .map(n=><option key={n} value={n}>{n} 像素</option>)}
        </select></label>
        {scope}
      </div>
      <small>细小目标建议少剪或不剪。剪边不改变原图。</small>
      {card.chat_method==='screen' && <p>{lines[2]}</p>}
      <details className="intake-more">
        <summary>换方案或调整目标</summary>
        <div className="work-actions">{methods}</div>
        <div className="work-actions">
          <button onClick={()=>act(card.single?'multiple':'single')}>{card.single?'保留多个目标':'只保留主体'}</button>
          {card.chat_method==='screen' && ([['bright','亮目标'],['dark','暗目标'],['auto','自动判断明暗']] as const).map(([op,t])=>
            <button key={t} onClick={()=>act(op)}>{t}</button>)}
        </div>
        {card.chat_method==='screen' && <p>检测到多个相似目标时，会过滤大小或形状异常的区域。</p>}
        <p>也可以说“整批标为 黄芪”或指定最小区域大小。</p>
      </details>
      <div className="work-actions">
        {!card.blocked && <button className="draft-primary" data-chat-step={operation==='start'?'annotate':undefined} onClick={()=>act(operation)}>{action}</button>}
        {cancel}
      </div>
    </fieldset>;
    const inspect = !!card.workbench?.length && <details className="intake-more">
      <summary>在工作台核对图片</summary>
      <div className="work-actions">
        {card.workbench.map(row=><button key={row.id} onClick={()=>void session.openAnnotation([row.id],'sam')}>{row.name}</button>)}
      </div>
    </details>;
    return <section className="draft-review annotation-review" aria-label={card.title} onKeyDown={event=>event.stopPropagation()}>
      <strong>{card.title} · {card.blocked?'需要补充条件':'等待确认'}</strong>
      <p>{card.note}</p>
      {lines.map((line,i)=><p key={i}>{line}</p>)}
      {!!card.issues?.length && <details><summary>查看跳过原因</summary>
        {card.issues.map((line,i)=><p key={i}>{line}</p>)}</details>}
      <fieldset disabled={disabled}>
        {card.independent && !card.blocked && <label><input type="checkbox" checked={!!card.declared || declared}
          disabled={card.declared} onChange={e=>setDeclared(e.target.checked)}/>{declaration}</label>}
        <div className="work-actions">
          {!card.blocked && <button className="draft-primary" data-chat-step={operation==='start'&&!card.independent?'annotate':undefined} disabled={card.independent && !declared && !card.declared}
            onClick={()=>act(operation,!!card.independent && !card.declared && declared)}>{action}</button>}
          {card.blocked && inspect}
          {card.operation!=='retry' && <details className="intake-more">
            <summary>调整方案与参考</summary>
            <div className="work-actions">
              <button onClick={()=>browse('rounds')}>查看参考轮次</button>
              {card.blocked && <button onClick={()=>browse('catalog')}>查看参考样本</button>}
              {!card.blocked && inspect}
            </div>
            <div className="work-actions">
              {adjustments.map(([op,text])=>
                <button key={op} onClick={()=>act(op)}>{text}</button>)}
            </div>
          </details>}
          <button onClick={()=>act('cancel_auto')}>取消方案</button>
        </div>
      </fieldset>
    </section>;
  }
  const change = object.trim() || batch.trim() || purpose;
  const register = () => card_ref && send({kind:'annotation_regions',card_ref,samples,
    ...(object.trim()?{object_id:object.trim()}:{}), ...(batch.trim()?{batch:batch.trim()}:{}), ...(purpose?{purpose}:{})});
  if (!card_ref && (catalog || card.kind==='rounds')) {
    return <button disabled={disabled} onClick={()=>browse(catalog?'catalog':'rounds')}>重新加载参考目录</button>;
  }
  return <section className="draft-review annotation-review" aria-label={card.title} onKeyDown={event=>event.stopPropagation()}>
    <strong>{card.title}</strong>
    <p>{card.note}</p>
    {card.classes?.length ? <p>{card.classes.join(' · ')}</p> : null}
    <fieldset disabled={disabled}>
      {!!lines.length && <details open={!!confirm || card.kind==='rounds'}>
        <summary>{catalog?'选择参考区域':'核对明细'} · {card.total} 项</summary>
        {lines.slice(page*8,page*8+8).map((line,i)=>{
          const sample=card.samples?.[i];
          return sample ? <p key={sample}><label><input type="checkbox" checked={samples.includes(sample)}
            onChange={e=>setSamples(e.target.checked?[...samples,sample]:samples.filter(s=>s!==sample))}/>{line}</label></p>
            : <p key={i}>{line}</p>;
        })}
        {lines.length>8 && <div className="work-actions">
          <button disabled={!page} onClick={()=>setPage(page-1)}>上一页</button>
          <span>{page+1} / {Math.ceil(lines.length/8)}</span>
          <button disabled={(page+1)*8>=lines.length} onClick={()=>setPage(page+1)}>下一页</button>
        </div>}
        {card.page!==undefined && <div className="work-actions">
          <button disabled={card.page<=1} onClick={()=>act('previous')}>上一页</button>
          第 {card.page} 页
          <button disabled={!card.more} onClick={()=>act('next')}>下一页</button>
        </div>}
        {catalog && samples.length>0 && <>
          <p>已选 {samples.length} 个区域。共同填写一个编号仅适用于同一实物。留空保留原登记。</p>
          <label>实物编号 <input maxLength={80} value={object} onChange={e=>setObject(e.target.value)}/></label>
          <label>批次 <input maxLength={80} value={batch} onChange={e=>setBatch(e.target.value)}/></label>
          <select aria-label="参考用途" value={purpose} onChange={e=>setPurpose(e.target.value as ReferencePurpose|'')}>
            <option value="">保留用途</option><option value="reference">用于参考</option><option value="test">保留为独立测试</option>
            <option value="exclude">暂不用</option>
          </select>
          <div className="work-actions">
            <button disabled={!change} onClick={()=>register()}>预览登记</button>
            <button disabled={!!change} onClick={()=>card_ref && send({kind:'annotation_regions',card_ref,samples})}>预览参考轮次</button>
          </div>
        </>}
      </details>}
      {!!card.issues?.length && <details><summary>不符合条件的原因</summary>{card.issues.map(s=><p key={s}>{s}</p>)}</details>}
      <div className="work-actions">
        {confirm && card.review_ref && <>
          <button className="draft-primary" onClick={()=>act(card.kind as 'labels'|'permission'|'freeze'|'reuse')}>{confirm}</button>
          <button onClick={()=>act('cancel')}>取消</button>
        </>}
        {card.rounds?.map(code=><button key={code} onClick={()=>card_ref && send({kind:'annotation_round',card_ref,operation:'use',code})}>使用 {code}</button>)}
        {card.renew?.map(code=><button key={'renew'+code} onClick={()=>card_ref && send({kind:'annotation_round',card_ref,operation:'renew',code})}>用 {code} 的样本重新预览</button>)}
        {catalog && <button onClick={()=>browse('rounds')}>查看参考轮次</button>}
        {catalog && !!card.usable && !samples.length && <button onClick={()=>act('use_all')}>预览会话内全部可用参考</button>}
        {card.kind!=='labels' && !catalog && <button onClick={()=>act('replace')}>更换参考样本</button>}
        {(catalog || card.kind==='rounds') && <button onClick={()=>act('close')}>关闭</button>}
        {card.cube_id && <button onClick={()=>void session.openAnnotation([card.cube_id!])}>打开标注工作台</button>}
        {!!card.workbench?.length && <details><summary>选择图片打开标注工作台</summary>
          {card.workbench.map(row=><button key={row.id} onClick={()=>void session.openAnnotation([row.id],'sam')}>{row.name}</button>)}
        </details>}
      </div>
    </fieldset>
  </section>;
}
