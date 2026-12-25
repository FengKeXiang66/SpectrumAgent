import {useEffect, useRef, useState} from 'react';
import type {Scalars} from './sse.ts';
import type {SendAction} from './ui-actions.ts';

type Sides<T> = {train:T[]; test:T[]};
type Identity = {object_id?:string;batch?:string;single?:boolean;regions?:Record<string,Identity>};
type ImageRow = {number:number;identity:Identity;previous:Identity;regions:{region_id:string;index:number}[]};
type Count = {images:number;objects:number;batches:number;groups:number;unknown:number[];no_batch:number[];covered:string[]};
type Audit = {level:string;goal:'object'|'batch';groups:number[][];crossed:number[][];unknown:number[];no_batch:number[];
  counts:{train:Count;test:Count};missing:Sides<string>;exposed:number[];band_tuned?:number[];mapping_version:number;
  conflicts:{kind:string;numbers:number[]}[]};
type Change = {field:string;before:unknown;after:unknown};
type ParameterIssue = {
  field:string; reason:string; code?:string; allowed?:string;
  current?:unknown; candidate?:unknown; specified?:unknown;
  recommendation?:{options:unknown[];basis:string;limitation:string};
};
type Details = {
  changes?:Change[]; parameter_issues?:ParameterIssue[]; test_usage?:string;
  mode?:string;audit?:Audit;images?:ImageRow[];alternatives?:number[][];
  request?:{seed:number;fraction:number};
  mapping?:{matched:number;replace:boolean;issues:Record<string,number[]>;declaration?:string;changed:number[]};
  available:number[]; current:Sides<number>; proposed?:Sides<number>; shared:boolean;
  covered?:Sides<string>; missing?:Sides<string>; classes:string[]; requested:number[];
  added?:number[]; removed?:number[];
};

function list(items:(number|string)[]) {
  return items.length ? items.join('、') : '无';
}

const fieldLabels:Record<string,string> = {
  test_numbers:'测试图片',test_usage:'测试用途',isolation_goal:'隔离目标',kind:'模型',n_estimators:'树数',max_depth:'最大深度',
  min_samples_leaf:'叶节点最少样本',random_state:'随机种子',kernel:'核函数',n_components:'成分数',
  op:'算子',window:'窗口',polyorder:'多项式阶数',derivative:'导数阶',delta_nm:'间距 (nm)',
  neighborhood:'空间邻域',sampling_stride:'采样步长',non_overlapping:'无重叠采样',region_method:'区域取谱',
  erosion_radius:'腐蚀半径',max_per_class:'每类上限',sampling_seed:'采样种子',
  top_k:'保留波段数',wavelengths_nm:'固定波长 (nm)',tolerance_nm:'容差 (nm)',C:'惩罚系数 C'
};
const valueLabels:Record<string,string> = {
  independent_test:'独立测试',development_regression:'开发验证',
  rf:'随机森林',svm:'SVM',plsda:'PLS-DA',savgol:'SG',object:'实物',batch:'实物及批次',
  region_mean:'区域均值',region_median:'区域中位数',eroded_mean:'腐蚀后均值'
};
function fieldName(field:string) {
  const step = field.match(/^preprocessing\[(\d+)\]/);
  const leaf = field.split('.').at(-1) ?? field;
  return (step ? '第 '+step[1]+' 步 · ' : '')+(fieldLabels[leaf] ?? leaf);
}
function valueText(value:unknown):string {
  if (value==null) return '未设置';
  if (typeof value==='boolean') return value?'开启':'关闭';
  if (Array.isArray(value)) return value.length ? value.map(valueText).join('、') : '无';
  return valueLabels[String(value)] ?? String(value);
}

function PlanDiff({changes,full=false}:{changes:Change[];full?:boolean}) {
  if(!changes.length) return null;
  return <table className="plan-diff">
    <thead><tr><th>修改内容</th><th>原值</th><th>拟议值</th></tr></thead>
    <tbody>{changes.map(({field,before,after})=><tr key={field}>
      <th scope="row">{fieldName(field)}{full && <small>{field}</small>}</th>
      {[before,after].map((value,i)=>{
        const text=valueText(value);
        return <td key={i}>{!full && text.length>32 ? text.slice(0,30)+'…' : text}</td>;
      })}
    </tr>)}</tbody>
  </table>;
}

const issueLabels:Record<string,string> = {
  source:'同源实物声明冲突 · 图片', unmatched:'未匹配来源或区域 · 数据行', duplicate:'重复数据行', conflict:'冲突数据行', empty:'空编号数据行',
  existing:'已有不同编号 · 图片', inconsistent:'图级与区域声明冲突 · 图片', legacy:'缺少来源或标注版本，请重新接入 · 图片'
};
function describeIdentity(value:Identity) {
  return [value.single?'单物':'',value.object_id && '实物 '+value.object_id,value.batch && '批次 '+value.batch]
    .filter(Boolean).join(' · ') || '未填写';
}

function MappingEditor({images, disabled, preview}:{images:ImageRow[];disabled:boolean;preview:(text:string,replace:boolean)=>void}) {
  const [numbers,setNumbers] = useState('');
  const [region,setRegion] = useState('');
  const [object,setObject] = useState('');
  const [batch,setBatch] = useState('');
  const [replace,setReplace] = useState(false);
  const [text,setText] = useState('source,sample_id,batch,region_id\n');
  const [error,setError] = useState('');
  const chosen = numbers.trim().split(/[，、,\s]+/).filter(Boolean);
  const regions = chosen.length===1 ? images.find(i=>String(i.number)===chosen[0])?.regions : undefined;
  function append() {
    const quote = (v:string)=>'"'+v.trim().replaceAll('"','""')+'"';
    const lines = chosen.map(n=>[n,object,batch,region].map(quote).join(','));
    setText(old=>old.trimEnd()+'\n'+lines.join('\n')+'\n');
    setNumbers(''); setRegion(''); setObject(''); setBatch('');
  }
  return <details className="split-editor">
    <summary>补录编号或导入分组表</summary>
    <p>同一实物的多张图可一起填写。多实物图请逐区域添加。空白项保留原值。</p>
    <fieldset disabled={disabled}>
      <label>图片编号<input placeholder="例如 1, 3" value={numbers} onChange={e=>{setNumbers(e.target.value);setRegion('');}}/></label>
      <label>范围<select value={region} onChange={e=>setRegion(e.target.value)}>
        <option value="">整张图片</option>
        {regions?.map(r=><option key={r.region_id} value={r.region_id}>区域 {r.index} · {r.region_id}</option>)}
      </select></label>
      <label>实物编号<input maxLength={160} value={object} onChange={e=>setObject(e.target.value)}/></label>
      <label>采集批次<input maxLength={160} value={batch} onChange={e=>setBatch(e.target.value)}/></label>
      <button disabled={!chosen.length||(!object.trim()&&!batch.trim())||chosen.some(n=>!/^\d+$/.test(n))}
        onClick={append}>添加到下方分组表</button>
      <label>导入 UTF-8 CSV，来源可填图片编号或 HDR 绝对路径
        <input type="file" accept=".csv" onChange={async e=>{
          const file=e.target.files?.[0]; if(!file) return;
          if(file.size>200000){setError('文件过大，请分批导入。');return;}
          try {setText(await file.text());setError('');} catch {setError('文件读取失败。');}
        }}/>
      </label>
      <textarea aria-label="分组表" rows={5} maxLength={200000} value={text} onChange={e=>{setText(e.target.value);setError('');}}/>
      <label><input type="checkbox" checked={replace} onChange={e=>setReplace(e.target.checked)}/>
        替换表内图片的全部旧映射（含未列出的区域与批次）</label>
      {error && <p className="image-split-warning">{error}</p>}
      <button disabled={!!error||!text.trim()||text.length>200000} onClick={()=>preview(text,replace)}>预览表内映射</button>
    </fieldset>
  </details>;
}

function Summary({title, sides}:{title:string; sides:Sides<number>}) {
  return <div><small>{title}</small><b>训练 {sides.train.length} 张</b><span>测试 {sides.test.length} 张</span></div>;
}

export default function ImageSplitCard({card, current, disabled, send}:{
  card:Scalars; current:boolean; disabled:boolean; send:SendAction
}) {
  const sending = useRef(false);
  const expiry = Number(card.expires_at)*1000;
  const [expired,setExpired] = useState(()=>Date.now()>=expiry);
  useEffect(()=>{
    if (!current || expired) return;
    const timer = window.setTimeout(()=>setExpired(true), Math.max(0,expiry-Date.now()));
    return ()=>window.clearTimeout(timer);
  },[current,expired,expiry]);
  if (typeof card.split_details_json!=='string') return null;
  const data:Details = JSON.parse(card.split_details_json);
  const {proposed, current:before, missing, covered} = data;
  const active = current && !expired;
  const {audit, mapping, mode, images} = data;
  const title = card.combined?'方案修改预览':mode==='audit'?'数据独立性详情':mapping?'实物与批次映射预览':mode==='group'?'按组划分预览':'整图划分预览';
  const preview_id=String(card.split_preview_id);
  const risk:Record<string,string> = {blocked:'阻断',high:'高风险',unknown:'未验证',warning:'有限制',low:'低风险'};
  const kinds:Record<string,string> = {source:'重复来源',object:'相同实物',batch:'同批次'};
  async function repreview(args:{mode:'group'|'images'|'mapping';goal?:'object'|'batch';test_numbers?:number[];csv_text?:string;replace?:boolean}) {
    if(sending.current||disabled||!active)return;
    sending.current=true;
    try {await send({kind:'workspace_repreview',preview_id,...args});} finally {sending.current=false;}
  }

  async function submit(kind:'workspace_split_apply'|'workspace_split_discard') {
    if (sending.current || disabled || !active) return;
    sending.current = true;
    try {
      await send({kind,preview_id:String(card.split_preview_id)});
    } finally {
      sending.current = false;
    }
  }

  const body = <>
    {data.changes && <>
      <p><b>{card.no_change?'无需更新':card.can_apply?'可以应用':'暂不能应用'}</b>
        {' · '}{card.parameters_valid?'参数预检通过':'参数待修正'}
        {mode==='keep'?' · 保持原划分':''}</p>
      <PlanDiff changes={data.changes.slice(0,4)}/>
      {card.issue && <p className="image-split-warning">{card.issue}</p>}
      <details>
        <summary>查看修改明细（{data.changes.length} 项）</summary>
        <div className="image-split-members">
          <PlanDiff changes={data.changes} full/>
          {data.parameter_issues?.map((item,i)=>
            <p className="image-split-warning" key={i}>
              <b>{item.code ? fieldName(item.field) : item.field}</b> · {item.reason}
              {'current' in item && <>　正式 {valueText(item.current)}</>}
              {'candidate' in item && <>　候选 {valueText(item.candidate)}</>}
              {'specified' in item && <>　指定 {item.specified===null?'清空或恢复默认':valueText(item.specified)}</>}
              {item.allowed && <><br/>约束　{item.allowed}</>}
              {item.recommendation && <><br/>可选修正　{valueText(item.recommendation.options)}
                <br/>{item.recommendation.basis}。{item.recommendation.limitation}。请在对话中选择后重新预检。</>}
            </p>)}
          {card.can_apply && <p>测试用途　{data.test_usage==='independent_test'?'独立测试':data.test_usage==='none'?'不设测试集（仅训练定型）':'开发验证'}</p>}
        </div>
      </details>
      <p>可在对话中继续调整。仅核对配置和数据隔离，未拟合模型。</p>
    </>}
    <div className="image-split-counts">
      <Summary title="当前方案" sides={before}/>
      {proposed && <Summary title="拟议方案" sides={proposed}/>}
    </div>
    {data.shared && proposed && <p>原方案按图内区域划分，两侧共用同一批图片，张数不能相加。拟议方案按整图留出，增减按含测试区域的图片统计。</p>}
    {proposed && <>
      <p>新增测试图片　{card.added_test || '无'}<br/>移出测试图片　{card.removed_test || '无'}</p>
      <p>类别覆盖　训练 {card.train_coverage}/{card.class_count} · 测试 {card.test_coverage}/{card.class_count}</p>
    </>}
    {!data.changes && card.issue && <p className="image-split-warning">{card.issue} 有效编号 {card.valid_numbers}</p>}
    {card.evaluation_limit && <p className="image-split-warning">测试缺类　{card.missing_test}。{card.evaluation_limit}</p>}
    {card.independence!==card.issue && <p>{card.independence}</p>}
    {card.study_notice && <p>{card.study_notice}</p>}
    {audit && <>
      <p><b>{risk[audit.level]} · {audit.goal==='batch'?'实物及批次隔离':'实物隔离'}</b> · {audit.groups.length} 组 · 实物编号覆盖 {card.coverage}%</p>
      {mode==='group' && data.request && <p>目标留出 {Math.round(data.request.fraction*100)}% 的组 · 种子 {data.request.seed}</p>}
      {(['train','test'] as const).map(side=>{
        const c=audit.counts[side];
        return <div key={side}>{side==='train'?'训练':'测试'}　{c.images} 图 · {c.objects} 实物 · {c.batches} 批次 · {c.groups} 组 · 缺实物号 {c.unknown.length} 图</div>;
      })}
      {audit.unknown.length>0 && <p>缺实物编号　{list(audit.unknown)}</p>}
      {audit.no_batch.length>0 && <p>缺批次编号　{list(audit.no_batch)}</p>}
      {!!audit.band_tuned?.length && <p>波段调参或开发验证已读取或可能已读取的留出图及关联组　{list(audit.band_tuned)}。仅可开发验证，请另选盲测组。</p>}
      {audit.exposed.length>0 && <p>已使用的测试图　{list(audit.exposed)}</p>}
      {audit.crossed.length>0 && <p className="image-split-warning">跨侧关联组　{audit.crossed.map(list).join(' / ')}</p>}
      {mapping && <>
        <p>匹配 {mapping.matched} 张 · 拟用映射版本 {audit.mapping_version}
          {mapping.declaration==='distinct'?' · 每图不同实物':mapping.declaration==='single'?' · 每图单物，跨图未知':''}</p>
        {mapping.replace && <p className="image-split-warning">确认后将替换图片 {list(mapping.changed)} 的全部旧映射。</p>}
        {Object.entries(mapping.issues).map(([k,v])=><p className="image-split-warning" key={k}>{issueLabels[k]}　{list(v)}</p>)}
      </>}
      <details open={!!mapping}>
        <summary>查看关联组、类别与区域编号</summary>
        <div className="image-split-members">
          <p>不可拆分组　{audit.groups.map(list).join(' / ')}</p>
          {audit.conflicts.map((c,i)=><div key={i}>{kinds[c.kind]}　{list(c.numbers)}</div>)}
          <p>训练缺类　{list(audit.missing.train)}<br/>测试缺类　{list(audit.missing.test)}</p>
          {images?.map(img=><div key={img.number}>
            <b>第 {img.number} 张</b>　{mapping && describeIdentity(img.previous)+' → '}{describeIdentity(img.identity)}
            {img.regions.map(r=><div key={r.region_id}>区域 {r.index} · {r.region_id}　
              {mapping && describeIdentity(img.previous.regions?.[r.region_id]??img.previous)+' → '}
              {describeIdentity({...img.identity,...img.identity.regions?.[r.region_id]})}</div>)}
          </div>)}
        </div>
      </details>
      {active && !card.inspect_only && mode!=='mapping' && <div className="work-actions intake-actions">
        {data.alternatives?.map(nums=><button key={nums.join()} disabled={disabled}
          onClick={()=>void repreview({mode:'images',goal:audit.goal,test_numbers:nums})}>预览改留 {list(nums)}</button>)}
        <button disabled={disabled} onClick={()=>void repreview({mode:'group',goal:'object'})}>按实物预览</button>
        <button disabled={disabled} onClick={()=>void repreview({mode:'group',goal:'batch'})}>按批次预览</button>
      </div>}
      {active && !card.inspect_only && !data.changes && images && <MappingEditor images={images} disabled={disabled}
        preview={(csv_text,replace)=>void repreview({mode:'mapping',csv_text,replace})}/>}
    </>}
    <details>
      <summary>查看划分明细</summary>
      <div className="image-split-members">
        <p>可用编号　{list(data.available)}</p>
        <p>原训练　{list(before.train)}<br/>原测试　{list(before.test)}</p>
        {proposed && <p>拟议测试　{list(data.requested)}{proposed && <><br/>拟议训练　{list(proposed.train)}</>}</p>}
        {data.added && data.removed && <p>新增测试　{list(data.added)}<br/>移出测试　{list(data.removed)}</p>}
        {covered && missing && <p>训练覆盖　{list(covered.train)}<br/>训练缺类　{list(missing.train)}
          <br/>测试覆盖　{list(covered.test)}<br/>测试缺类　{list(missing.test)}</p>}
      </div>
    </details>
  </>;
  return <section className="agent-bubble image-split">
    {active ? <>
      <strong>{title} · 修订 {card.split_revision}</strong>
      <p>仅预览，训练草稿尚未修改</p>
      {body}
      <div className="work-actions intake-actions">
        {mode!=='audit' && <button className="draft-primary" disabled={disabled || card.can_apply!==true}
          onClick={()=>void submit('workspace_split_apply')}>{card.combined?'应用到训练草稿':mapping?'确认映射':'应用此划分'}</button>}
        {mode!=='audit' && <button disabled={disabled} onClick={()=>void submit('workspace_split_discard')}>放弃预览</button>}
      </div>
    </> : <details className="draft-history">
      <summary>{title} · 修订 {card.split_revision} · {current?'已过期，请重新预览':'历史记录'}</summary>
      {body}
    </details>}
  </section>;
}
