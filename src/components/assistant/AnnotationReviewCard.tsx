import { useEffect, useState } from 'react';
import type { AnnotationCard } from './api';
import type { AssistantSession } from './useSession';

const confirmation = {permission:'确认参考用途',freeze:'确认生成参考轮次',reuse:'确认使用参考轮次',
  labels:'确认创建标签',catalog:'',rounds:'',mapping:'',automatic:''};

const declaration = '确认参考实物编号真实，待处理图片中没有参考实物的重复采集';
const execute = {start:'确认开始自动标注',verify:'确认重新核验',resegment:'确认重新分割',retry:'确认重试'};

export default function AnnotationReviewCard({card,session}:{card:AnnotationCard;session:AssistantSession}) {
  const [page,setPage] = useState(0);
  const [samples,setSamples] = useState<string[]>([]);
  const [object,setObject] = useState('');
  const [batch,setBatch] = useState('');
  const [purpose,setPurpose] = useState('');
  const [declared,setDeclared] = useState(false);
  const [expired,setExpired] = useState(false);
  useEffect(()=>{
    if (card.remaining_ms===undefined) return;
    const timer=setTimeout(()=>setExpired(true),card.remaining_ms);
    return ()=>clearTimeout(timer);
  },[card.remaining_ms,card.review_ref]);
  const disabled = !session.canSend || !!session.state.pending;
  const send = (content:string)=>void session.request({content},{preserveComposer:true});
  const lines = card.lines??[];
  const confirm = confirmation[card.kind];
  const selected = samples.join('、');
  const catalog = card.kind==='catalog';
  if (card.kind==='automatic' && card.operation && card.review_ref) {
    if (expired || card.remaining_ms===0) return <p>{card.title}已过期，请重新预览。</p>;
    const action = execute[card.operation];
    const suffix = ' #'+card.review_ref;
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
          {!card.blocked && <button className="draft-primary" disabled={card.independent && !declared && !card.declared}
            onClick={()=>send((card.independent && !card.declared ? declaration+'，':'')+action+suffix)}>{action}</button>}
          {card.blocked && inspect}
          {card.operation!=='retry' && <details className="intake-more">
            <summary>调整方案与参考</summary>
            <div className="work-actions">
              <button onClick={()=>send('查看参考轮次')}>查看参考轮次</button>
              {card.blocked && <button onClick={()=>send('查看参考样本')}>查看参考样本</button>}
              {!card.blocked && inspect}
            </div>
            <div className="work-actions">
              {['每张图只有一个主体','一张图可能有多个物体','使用内部取样提纯',
                '使用人工参考样本提纯','使用已确认的图片类别','恢复默认设置'].map(text=>
                <button key={text} onClick={()=>send(text)}>{text}</button>)}
            </div>
          </details>}
          <button onClick={()=>send('取消当前自动标注方案'+suffix)}>取消方案</button>
        </div>
      </fieldset>
    </section>;
  }
  const change = [object.trim()&&'实物编号为“'+object.trim()+'”',batch.trim()&&'批次为“'+batch.trim()+'”',purpose]
    .filter(Boolean).join('，');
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
          <button disabled={card.page<=1} onClick={()=>send('上一页')}>上一页</button>
          第 {card.page} 页
          <button disabled={!card.more} onClick={()=>send('下一页')}>下一页</button>
        </div>}
        {catalog && samples.length>0 && <>
          <p>已选 {samples.length} 个区域。共同填写一个编号仅适用于同一实物。留空保留原登记。</p>
          <label>实物编号 <input maxLength={80} value={object} onChange={e=>setObject(e.target.value)}/></label>
          <label>批次 <input maxLength={80} value={batch} onChange={e=>setBatch(e.target.value)}/></label>
          <select aria-label="参考用途" value={purpose} onChange={e=>setPurpose(e.target.value)}>
            <option value="">保留用途</option><option>授权作为参考</option><option>保留为独立测试</option>
            <option>排除参考用途</option><option>撤销参考授权</option>
          </select>
          <div className="work-actions">
            <button disabled={!change} onClick={()=>send('登记参考区域 '+selected+'，'+change)}>预览登记</button>
            <button disabled={!!change} onClick={()=>send('用参考区域 '+selected+' 预览参考轮次')}>预览参考轮次</button>
          </div>
        </>}
      </details>}
      {!!card.issues?.length && <details><summary>不符合条件的原因</summary>{card.issues.map(s=><p key={s}>{s}</p>)}</details>}
      <div className="work-actions">
        {confirm && card.review_ref && <>
          <button className="draft-primary" onClick={()=>send(confirm+' #'+card.review_ref)}>{confirm}</button>
          <button onClick={()=>send('取消当前方案 #'+card.review_ref)}>取消</button>
        </>}
        {card.rounds?.map(code=><button key={code} onClick={()=>send('使用参考轮次 '+code)}>使用 {code}</button>)}
        {card.renew?.map(code=><button key={'renew'+code} onClick={()=>send('重新预览参考轮次 '+code)}>用 {code} 的样本重新预览</button>)}
        {catalog && <button onClick={()=>send('查看参考轮次')}>查看参考轮次</button>}
        {catalog && !!card.usable && !samples.length && <button onClick={()=>send('使用已授权参考样本')}>预览会话内全部可用参考</button>}
        {card.kind!=='labels' && !catalog && <button onClick={()=>send('更换参考样本')}>更换参考样本</button>}
        {(catalog || card.kind==='rounds') && <button onClick={()=>send('关闭参考目录')}>关闭</button>}
        {card.cube_id && <button onClick={()=>void session.openAnnotation([card.cube_id!])}>打开标注工作台</button>}
        {!!card.workbench?.length && <details><summary>选择图片打开标注工作台</summary>
          {card.workbench.map(row=><button key={row.id} onClick={()=>void session.openAnnotation([row.id],'sam')}>{row.name}</button>)}
        </details>}
      </div>
    </fieldset>
  </section>;
}
