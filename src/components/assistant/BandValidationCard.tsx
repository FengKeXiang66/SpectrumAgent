import { useEffect, useRef, useState } from 'react';
import { agent } from './api';
import type { AssistantSession } from './useSession';
import './bandTrial.css';

const metrics = {recall:'召回率', precision:'精确率', iou:'IoU', false_rate:'背景误选率'};
const scopes = {session:'会话清单',workspace:'训练清单',intake:'导入清单'};
type Metric = keyof typeof metrics;
type Small = {small:number; missed:number; partial:number; unrated:number};
type Score = Small & Record<Metric,number|null> & {
  fn_threshold:number; fn_area:number; fp_fill:number|null;
  threshold:number; valid:number; predicted:number; tp:number; fn:number; fp:number|null; tn:number|null;
};
type Row = {
  number:number; version?:number|null; ready:boolean; declared:boolean; reason:string;
  pixels?:number; foreground?:number; candidate?:number; background_confirmed?:boolean; reused?:boolean;
  background?:number; ignored?:number; invalid?:number; lost?:number; common?:number;
  evaluated_fg?:number; evaluated_bg?:number; error?:string; scores?:Record<string,Score>;
};
type Plan = {letter:string; band:number; wavelength:number|null; source:string; threshold:number|null;
  polarity:'bright'|'dark'; min_area:number; fill:boolean};
type Summary = {included:number; small:Record<string,Small>; metrics:Record<Metric,{
  numbers:number[]; values:Record<string,{mean:number; pooled:number; counts:Record<string,number>}>}>};
type Goal='object'|'batch';
type Protocol='fixed'|'leave_one_group_out';
type Objective='recall'|'iou'|'miss_rate';
type Edit={slot:number;index:number;object_id:string;batch:string};
export type ValidationReview={preparation:string;grouping:Goal;protocol:Protocol;objective:Objective|null;edits:Edit[]};
type GroupPlan=Omit<ValidationReview,'edits'|'preparation'> & {
  rule:string; focus:Key|null; objects:number; batches:number; errors:string[]; warnings:string[];
  groups:{id:string;numbers:number[];basis:string[]}[]; folds:{training:string[];held:string}[];
  inputs:{slot:number;title:string;version:number|null;mapping:string;sources:string[];
    slots:{index:number;region:string;pixels:number;object_id:boolean;batch:boolean}[]}[];
};
const names={...metrics,miss_rate:'小区域完全漏选率'};
type Key=keyof typeof names;
const keys=Object.keys(names) as Key[];
type MapOf<T>=Record<string,T>;
type Counts=MapOf<number|null>;
type Range={numbers:number[];excluded:MapOf<string>};
type Spread={min:number;max:number;sd:number|null};
type Difference=Spread & {mean:number;by_group:MapOf<number>;largest:string[];better:number;same:number;worse:number;
  without?:MapOf<{mean:number;change:number;reversed:boolean}>;low?:number;high?:number;influential?:string[];reversal?:boolean};
type Statistics={
  metrics:Record<Key,{groups:string[];numbers:number[];
    values:MapOf<Spread & {mean:number|null;image_mean:number;pooled:number}>;differences:MapOf<Difference>}>;
  groups:MapOf<{small:MapOf<Small>;metrics:Record<Key,Range & {counts:MapOf<Counts>;rates:MapOf<number>}>}>;
  selection?:{wins:MapOf<number>;successful:number;metrics:Record<Key,{n:number;mean:number|null}>;
    folds:{training:string[];held:string;usable:string[];scores:MapOf<number>;selected:string|null;tied:string[];
      reason?:string;missing:MapOf<string>;held_scores:MapOf<Range & {score:number;counts:Counts}>}[]};
};
type Card = {grouping?:GroupPlan; statistics?:Statistics; stage:'prepare'|'report'; preparation?:string; expires_in?:number; created?:string;
  plans:Plan[]; rows:Row[]; scope:keyof typeof scopes; summary?:Summary; rule:string;
  label:string; limit:number; level:string; origin:string|null; reading:string; mode:string; unit:string|null; scale:number|null};
type Props = {session:AssistantSession; reference:string; initial?:boolean};
export type ValidationView = Card | {images:Record<string,string>} | {interrupted:string};
const pct = (n:number) => (100*n).toFixed(2)+'%';
const delta = (a:number,b:number) => (a>b?'+':'')+((a-b)*100).toFixed(2)+' 个百分点';
const metricNames = Object.keys(metrics) as Metric[];
const tiny = (s:Small) => (s.small ? '完全漏选 '+s.missed+'/'+s.small+'，部分漏选 '+s.partial : '没有完整可评小区域')+'，不可评 '+s.unrated;
const toggle = (list:number[],n:number) => list.includes(n)?list.filter(k=>k!==n):[...list,n];

const rate=(value?:number|null)=>value==null?'—':pct(value);
const points=(value:number)=>(value>0?'+':'')+value.toFixed(2);
const exclusions=(data:Range)=>Object.entries(data.excluded).map(([n,v])=><div key={n}>第{n}张 · {v}</div>);
const counts=(data:Counts)=>['tp','fp','fn','tn','missed','small','partial','unrated'].map((k,i)=>
  ['TP','FP','FN','TN','完全漏选','完整可评','部分漏选','不可评'][i]+' '+(data[k]??'—')).join(' · ');

function Members({plan}:{plan:GroupPlan}){
  return <section>
    <strong>按{plan.grouping==='object'?'实物':'批次和实物'} · {plan.groups.length} 个{plan.errors.length?'暂定':'不可拆'}组</strong>
    <div>已知 {plan.objects} 个实物 · {plan.batches} 个批次 · {plan.protocol==='fixed'?'固定比较':
      '逐组留出 · '+(plan.objective?names[plan.objective]:'请选择主指标')}</div>
    {plan.groups.map(g=><details key={g.id}><summary>{g.id} · 第{g.numbers.join('、')}张</summary>
      {g.basis.map(v=><div key={v}>{v}</div>)}</details>)}
    {plan.errors.map(e=><p key={e} role="alert">{e}</p>)}
    {plan.warnings.map(w=><div className="band-warning" key={w}>{w}</div>)}
    <details><summary>映射依据与版本</summary>{plan.inputs.map(s=><div key={s.slot}>
      {s.title} {s.version?'v'+s.version:'无正式版本'} · {s.sources.join('、')||'待补'} · {s.mapping}
      {s.slots.slice(1).map(r=><div key={r.index}>{r.region} · {r.pixels} px · {r.object_id?'实物已核':'缺实物'} · {r.batch?'批次已核':'缺批次'}</div>)}
    </div>)}</details>
  </section>;
}

function Preparation({session,card:original,reference}:Props & {card:Card}) {
  const [preview,setPreview]=useState<Card>();
  const card=preview??original;
  const plan=card.grouping;
  const [goal,setGoal]=useState<Goal>(plan?.grouping??'object');
  const [protocol,setProtocol]=useState<Protocol>(plan?.protocol??'fixed');
  const [objective,setObjective]=useState<Objective|null>(plan?.objective??null);
  const [edits,setEdits]=useState<MapOf<Edit>>({});
  const [dirty,setDirty]=useState(false);
  const [reviewing,setReviewing]=useState(false);
  const [error,setError]=useState('');
  const update=()=>{setDirty(true);setManual([]);setBackground([]);setError('');};
  const review=async()=>{
    if (!session.active || !card.preparation) return;
    setReviewing(true);
    try {
      const data=await agent.bandValidation(session.active.id,reference,session.workspace,0,{
        preparation:card.preparation, grouping:goal, protocol, objective:protocol==='fixed'?null:objective,
        edits:Object.values(edits).filter(e=>e.object_id.trim()||e.batch.trim())
      });
      if ('interrupted' in data) {setError(data.interrupted);return;}
      if (!('stage' in data)||data.stage!=='prepare') throw new Error();
      setPreview(data);setDirty(false);setManual([]);setBackground([]);setError('');
    } catch {setError('预览失败，可能涉及封存关联、无效编号或版本变化。请核对来源与隔离，必要时重新准备。');}
    finally {setReviewing(false);}
  };
  const [manual,setManual] = useState<number[]>([]);
  const [background,setBackground] = useState<number[]>([]);
  const letters = card.plans.map(p=>p.letter).join('、');
  const blocked = dirty||reviewing||!!plan?.errors.length||card.rows.some(r=>!r.ready);
  const needed = card.rows.filter(r=>r.ready&&!r.declared).map(r=>r.number);
  const eligible = card.rows.filter(r=>r.ready).map(r=>r.number);
  const question = '用'+scopes[card.scope]+'第'+eligible.join('、')+'张的正式标注比较当前组方案'+letters;
  const all='用'+scopes[card.scope]+'第'+card.rows.map(r=>r.number).join('、')+'张的正式标注比较当前组方案'+letters;
  const ask=(label:string,prompt:string)=><button type="button" disabled={!!session.content}
    onClick={()=>session.editComposer(prompt)}>{label}</button>;
  return <>
    {!plan ? <div className="band-controls">{ask('按实物重新准备',all+'，按实物分组')}{ask('按批次重新准备',all+'，按采集批次分组')}</div> :
      <>
        <fieldset disabled={reviewing} className="validation-settings">
          <legend>分组验证设置</legend>
          <label>隔离目标 <select value={goal} onChange={e=>{setGoal(e.target.value as Goal);update();}}>
            <option value="object">按实物</option><option value="batch">按采集批次</option></select></label>
          <label>计算方式 <select value={protocol} onChange={e=>{setProtocol(e.target.value as Protocol);update();}}>
            <option value="fixed">固定方案比较</option><option value="leave_one_group_out">逐组留出重选</option></select></label>
          {protocol!=='fixed'&&<>
            <label>主指标 <select value={objective??''} onChange={e=>{setObjective(e.target.value as Objective||null);update();}}>
              <option value="">请选择</option><option value="recall">召回率最大</option><option value="iou">IoU 最大</option>
              <option value="miss_rate">小区域完全漏选率最小</option></select></label>
            <p>只用其他至少两组选择，并列按 {letters} 的顺序。IoU 需要核实背景，漏选率需要完整可评小区域。留出失败不换方案。</p>
          </>}
          <details><summary>补充实物与批次编号</summary>
            <p>同物请填写相同实物编号。整图填写实物编号即声明全图只有这一件实物。多物请逐区域填写。留空不作推断，已知映射不能覆盖。重新预览需包含本次全部补充。</p>
            {plan.inputs.map(s=><details key={s.slot}><summary>{s.title} · {s.sources.join('、')||'缺身份'}</summary>
              {s.slots.map(r=>{
                const id=s.slot+'-'+r.index;
                const edit=edits[id]??{slot:s.slot,index:r.index,object_id:'',batch:''};
                return <div key={id} className="validation-fields">
                  <span>{r.index?'区域 '+r.region+' · '+r.pixels+' px':'整图'}</span>
                  {(['object_id','batch'] as const).map(k=><label key={k}>{k==='batch'?'批次':'实物'}
                    <input type="text" maxLength={128} autoComplete="off" value={edit[k]}
                      placeholder={r[k]?'已有依据':'未填'} onChange={e=>{setEdits({...edits,[id]:{...edit,[k]:e.target.value}});update();}}/></label>)}
                </div>;
              })}
            </details>)}
          </details>
          <button type="button" disabled={!dirty||!session.enabled} onClick={()=>void review()}>重新预览分组</button>
          {dirty&&<p role="status">条件已改，以下仍是上次预览。请重新预览后确认。</p>}
          {error&&<p role="alert">{error}</p>}
        </fieldset>
        <Members plan={plan}/>
        {plan.folds.length>0&&<details><summary>计划留出 {plan.folds.length} 折</summary>
          {plan.folds.map(f=><div key={f.held}>{f.training.join('、')} 选择，留出 {f.held}</div>)}</details>}
        <p>点击开始即确认本次分组和身份补充。实际访问后保留关联以保护盲测，训练草稿、参考用途和标注保持不变。</p>
        {ask('填写仅做逐图验证',all+'，仅做逐图验证')}
      </>}
    <p>请逐图确认该正式版本为独立手绘、目标完整，且未参与方案 {letters} 调参。背景可选，默认仅评价前景。</p>
    {card.rows.map(r=><section key={r.number}>
      <strong>第 {r.number} 张 {r.version?'· v'+r.version:''}</strong>
      {!r.ready ? <p role="alert">无法使用 · {r.reason}</p> : <>
        <div>已核实手绘前景 {r.foreground} px · 原图 {r.pixels} px</div>
        <details><summary>来源和使用历史</summary>{r.reason}</details>
        {r.declared ? <span>已沿用同方案、同版本声明。如需撤回，请在对话中说明并重新准备。</span> :
          <label><input type="checkbox" checked={manual.includes(r.number)}
            onChange={()=>setManual(toggle(manual,r.number))}/>我确认该图符合以上三项</label>}
        {!!r.candidate && <label><input type="checkbox" checked={background.includes(r.number)}
          onChange={()=>setBackground(toggle(background,r.number))}/>我已逐图核实其余 {r.candidate} px 为背景（已排除前景、擦除、不确定和冲突，本次有效）</label>}
      </>}
    </section>)}
    <p>开始后按图记录开发验证使用。已访问图片及关联组不能再作全新盲测。不会修改标注或应用方案。</p>
    <div className="band-controls">
      {needed.length>1 && !blocked && <button type="button" onClick={()=>setManual(manual.length===needed.length?[]:needed)}>
        {manual.length===needed.length?'撤回本次手绘声明':'我已逐图核对，确认全部手绘声明'}</button>}
      {!plan && blocked && !!eligible.length && <button type="button" disabled={!!session.content}
        onClick={()=>session.editComposer(question)}>填写仅用第 {eligible.join('、')} 张重新准备</button>}
      <button type="button" disabled={blocked||!session.enabled||!!session.state.pending||!card.preparation||
        !session.workspace.band_canvas||session.workspace.band_canvas.unfinished||manual.length!==needed.length}
        onClick={()=>card.preparation && void session.sendAction({kind:'band_validation_start',preparation:card.preparation,manual,background})}>
        {plan?'开始分组验证':'开始开发验证'}</button>
    </div>
    {session.state.pending && <p>有其他待确认操作，当前无法提交。</p>}
  </>;
}

const modes = ['误差对照','真实预测','漏选','误选','忽略区'];
const palette = [[0,0,0],[0,222,168],[255,91,66],[255,192,23],[162,146,214],[162,146,214]];
function Layer({png,mode}:{png:string;mode:number}) {
  const ref = useRef<HTMLCanvasElement>(null);
  useEffect(()=>{
    const image = new Image();
    image.onload = ()=>{
      const canvas = ref.current;
      if (!canvas) return;
      canvas.width=image.width; canvas.height=image.height;
      const ctx=canvas.getContext('2d');
      if (!ctx) return;
      ctx.drawImage(image,0,0);
      const pixels=ctx.getImageData(0,0,image.width,image.height);
      for(let i=0;i<pixels.data.length;i+=4){
        const code=Math.round(pixels.data[i]/40);
        const color=mode===1 ? ([1,3,5].includes(code)?1:0) :
          mode===0 ? code : mode===4 ? (code>=4?4:0) : code===mode ? code:0;
        pixels.data.set(palette[color],i);
        pixels.data[i+3]=color>=4?124:color?210:0;
      }
      ctx.putImageData(pixels,0,0);
    };
    image.src='data:image/png;base64,'+png;
    return ()=>{image.onload=null;};
  },[mode,png]);
  return <canvas ref={ref}/>;
}

function Overlays({session,reference,row}:Props & {row:Row}) {
  const [images,setImages]=useState<Record<string,string>>();
  const [mode,setMode]=useState(0);
  const [zoom,setZoom]=useState(1);
  const [open,setOpen]=useState(false);
  const [failed,setFailed]=useState(false);
  const id=session.active?.id;
  const identity=JSON.stringify(session.workspace);
  useEffect(()=>{
    if (!open || !id) return;
    let live=true;
    setFailed(false);
    void agent.bandValidation(id,reference,JSON.parse(identity),row.number).then(data=>{
      if (live && 'images' in data) setImages(data.images);
    }).catch(()=>{if(live)setFailed(true);});
    return ()=>{live=false;};
  },[id,reference,identity,open,row.number]);
  return <details onToggle={e=>{setOpen(e.currentTarget.open);if(!e.currentTarget.open)setImages(undefined);}}>
    <summary>查看分割与误差区域</summary>
    {failed ? <p>差异图已过期或暂不可用，请重开核对。统计保留。</p> : !images ? '正在读取…' : <>
      <div className="band-controls">{modes.map((m,i)=><button type="button" key={m} disabled={i===3&&!row.evaluated_bg}
        aria-pressed={i===mode} onClick={()=>setMode(i)}>{m}</button>)}</div>
      <div>{mode===1?'青绿为全图预测，含评价范围外的选中像素':'青绿命中 · 红色漏选 · 黄色误选 · 紫色忽略或无效'}。首方案灰度底图，缩略显示可能遗漏细粒。</div>
      <label>同步放大 {zoom}× <input type="range" min={1} max={6} value={zoom} onChange={e=>setZoom(+e.target.value)}/></label>
      <div className="validation-scroll"><div className="validation-images" style={{width:zoom*100+'%'}}>
        {Object.keys(row.scores??{}).map(l=><div key={l}><b>{l}</b>
          <div><img src={'data:image/png;base64,'+images.base} alt={'第'+row.number+'张，方案'+l+' '+modes[mode]}/>
          <Layer png={images[l]} mode={mode}/></div></div>)}
      </div></div>
    </>}
  </details>;
}

function GroupReport({plan,stats}:{plan:GroupPlan;stats:Statistics}){
  const selection=stats.selection;
  return <>
    <Members plan={plan}/>
    {selection&&<section>
      <strong>逐组重选规则 · 主指标成功 {selection.successful}/{selection.folds.length} 折</strong>
      <p>获选次数 {Object.entries(selection.wins).map(([l,n])=>l+' '+n).join('、')}。折间选择组重叠，结果仅描述该选择规则。</p>
      {keys.map(k=><div key={k}>留出{names[k]} · {rate(selection.metrics[k].mean)}（{selection.metrics[k].n} 折）</div>)}
      {selection.folds.map(f=><details key={f.held}><summary>留出 {f.held} · {f.selected?'选中 '+f.selected:f.reason}
        {f.tied.length>1?' · '+f.tied.join('、')+' 并列，按冻结顺序选':''}</summary>
        <div>选择组 {f.training.join('、')} · 共同可评 {f.usable.length} 组 {f.usable.join('、')}</div>
        {f.training.filter(g=>!f.usable.includes(g)).map(g=><div key={g}>{g} 不可比
          {exclusions(stats.groups[g].metrics[plan.objective!])}</div>)}
        {Object.entries(f.scores).map(([l,v])=><div key={l}>{l} 选择侧 {rate(v)}</div>)}
        {f.selected&&keys.map(k=>{
          const v=f.held_scores[k];
          return v?<details key={k}><summary>{names[k]} {rate(v.score)} · 第{v.numbers.join('、')}张</summary>
            {counts(v.counts)}{exclusions(v)}</details>:<div key={k}>{names[k]} · {f.missing[k]}</div>;
        })}
      </details>)}
    </section>}
    <section><strong>固定方案 · 组等权与稳定性</strong>
      <div>差值为候选减首方案，单位为百分点。误选率和完全漏选率越低越好。</div>
      {[...keys].sort((a,b)=>Number(b===(plan.objective??plan.focus))-Number(a===(plan.objective??plan.focus))).map(k=>{
        const m=stats.metrics[k];
        return <details key={k}><summary>{names[k]} · {m.groups.length} 组 · {m.numbers.length} 张
          {m.groups.length>=2?<div>{Object.entries(m.values).map(([l,v])=>l+' '+rate(v.mean)).join('　')}
            {Object.entries(m.differences).map(([l,d])=>'　'+l+' 差 '+points(d.mean))}</div>:' · 不作跨组判断'}</summary>
          <div>共同图片 {m.numbers.join('、')||'无'} · {m.groups.join('、')}</div>
          {m.groups.length>=2&&Object.entries(m.values).map(([l,v])=><p key={l}>{l} · 组间 {rate(v.min)} 至 {rate(v.max)}
            ，样本标准差 {rate(v.sd)}，逐图平均 {rate(v.image_mean)}，全局合并 {rate(v.pooled)}</p>)}
          {Object.entries(m.differences).map(([l,d])=><section key={l}>
            <b>{l} 平均差 {points(d.mean)} · 改善 {d.better} / 持平 {d.same} / 下降 {d.worse}</b>
            <div>差异最大 {d.largest.join('、')} · 差值范围 {points(d.min)} 至 {points(d.max)} · 样本标准差 {d.sd==null?'—':d.sd.toFixed(2)}</div>
            {d.without?<div>去掉一组后的差异范围 {points(d.low!)} 至 {points(d.high!)}，
              影响最大 {d.influential?.join('、')}，{d.reversal?'出现':'未出现'}方向反转</div>:'少于三个可比组，不分析逐一移除。'}
            {Object.entries(d.by_group).map(([g,v])=>{
              const w=d.without?.[g];
              return <div key={g}>{g} 差 {points(v)}{w&&' · 去掉后 '+points(w.mean)+'（变化 '+points(w.change)+'）'+(w.reversed?'方向反转':'')}</div>;
            })}
          </section>)}
        </details>;
      })}
    </section>
    <section><strong>逐组原始计数与范围</strong>
      {Object.entries(stats.groups).map(([g,item])=><details key={g}><summary>{g} · 第{plan.groups.find(x=>x.id===g)?.numbers.join('、')}张</summary>
        {Object.entries(item.small).map(([l,v])=><div key={l}>{l} · {tiny(v)}</div>)}
        {keys.map(k=>{
          const v=item.metrics[k];
          return <details key={k}><summary>{names[k]} · {v.numbers.length?'第'+v.numbers.join('、')+'张':'不可比'}
            <div>{Object.entries(v.rates).map(([l,x])=>l+' '+rate(x)).join('　')}</div></summary>
            {Object.entries(v.counts).map(([l,c])=><p key={l}>{l} · {counts(c)}</p>)}{exclusions(v)}
          </details>;
        })}
      </details>)}
    </section>
    <p>小区域完全漏选率为完全漏选数除以完整可评小区域数。多物关联组只占一份权重。像素和区域数不能作为独立样本量。标准差和移除范围不代表置信区间，仅适用于本次开发图和冻结规则。</p>
  </>;
}

function Report({session,reference,card,summary}:Props & {card:Card; summary:Summary}) {
  const letters=card.plans.map(p=>p.letter);
  const ask=(text:string)=><button type="button" disabled={!!session.content}
    onClick={()=>session.editComposer(text)}>{text}</button>;
  return <>
    <p>{card.created?.slice(0,16).replace('T',' ')} UTC · 请求 {card.rows.length} 张，进入统计 {summary.included} 张</p>
    {card.grouping&&card.statistics&&<GroupReport plan={card.grouping} stats={card.statistics}/>}
    <div className="band-controls">{ask('按实物分组比较一下')}{ask('按采集批次分组还能比较吗？')}
      {card.grouping&&<>{ask('最近验证报告哪个组对召回影响最大？')}{ask('每次用其他组挑方案，再看留出的组效果怎么样？')}</>}</div>
    {summary.included!==card.rows.length && <p className="band-warning">有不可比图片，不作全组优胜结论。</p>}
    {card.rows.some(r=>r.reused)&&<p className="band-warning">包含复用开发数据，不能作为新的独立证据。</p>}
    {summary.included>0 && <><strong>小标注区域 · 面积 ≤ {card.limit} px</strong>
      {letters.map(l=><div key={l}>{l} · {tiny(summary.small[l])}</div>)}</>}
    <section><strong>逐图平均 / 合并计数</strong>
      {metricNames.map(k=>{
        const {numbers,values}=summary.metrics[k];
        const base=values[letters[0]];
        return <details key={k}><summary>{metrics[k]} · {numbers.length} 张
          {numbers.length>0 && <div>{letters.map(l=>l+' '+pct(values[l].mean)+' / '+pct(values[l].pooled)).join('　')}</div>}</summary>
          {!numbers.length ? (k==='recall'?'无可比图片':k==='precision'&&summary.metrics.iou.numbers.length?
            '至少一项无预测正例，无法配对':'缺少共同有效的已核实背景或无可比图') : <>
            <div>共同图片 {numbers.join('、')}{letters.length>1?' · 差值相对 '+letters[0]:''}</div>
            {letters.map(l=>{
              const v=values[l];
              return <div key={l}>{l} · {pct(v.mean)} / {pct(v.pooled)}
                {v!==base && <div>差值 {delta(v.mean,base.mean)} / {delta(v.pooled,base.pooled)}</div>}
                <small>{Object.entries(v.counts).map(([key,n])=>key.toUpperCase()+' '+n).join(' · ')}</small>
              </div>;
            })}
          </>}
        </details>;
      })}
    </section>
    <section><strong>逐图结果与不可比原因</strong>
      {card.rows.map(r=><details key={r.number}><summary>第 {r.number} 张 · v{r.version} · {r.error?'不可比':'共同评价 '+r.common+' px'}</summary>
        <p>{r.reason}</p>
        <div>{r.declared?'沿用版本声明':'本次确认手绘'} · {r.background_confirmed?'本次确认背景':'仅前景'}{r.reused?' · 复用开发图':''}</div>
        {r.error && <p className="band-warning">{r.error}</p>}
        {r.common!=null && <div>原图 {r.pixels} px · 前景 {r.foreground} · 核实背景 {r.background} · 忽略 {r.ignored}
          <br/>全图无效 {r.invalid}（可与忽略重叠） · 已知范围损失 {r.lost}
          <br/>共同有效前景 {r.evaluated_fg} · 背景 {r.evaluated_bg} · 覆盖原图 {pct(r.common/r.pixels!)}</div>}
        {r.scores && <>
          {!r.evaluated_bg && <p>{r.background_confirmed?'已核实背景全部失效':'缺少已核实背景'}，FP、TN、精确率、IoU、背景误选率均不可计算。</p>}
          {letters.map(l=>{
            const s=r.scores![l];
            return <section key={l}>
              <strong>{l} · 实际阈值 {s.threshold}</strong> · 全图预测 {s.predicted} / 有效 {s.valid}
              <div>TP {s.tp} · FN {s.fn} · FP {s.fp??'—'} · TN {s.tn??'—'}</div>
              <div>漏选中未过阈值 {s.fn_threshold}，通过后被面积过滤 {s.fn_area}
                {s.fp_fill!=null && ' · 填孔引入误选 '+s.fp_fill}</div>
              {metricNames.map(k=><span key={k}>{metrics[k]} {s[k]==null?'—':pct(s[k])}　</span>)}
              {!!r.evaluated_bg && s.precision==null && <div>没有预测正例，精确率分母为零。</div>}
              <div>{tiny(s)}</div>
            </section>;
          })}
          {letters.length>1 && <details><summary>与 {letters[0]} 的差值</summary>
            {letters.slice(1).map(l=>{
              const a=r.scores![letters[0]], b=r.scores![l];
              return <div key={l}>{l} − {letters[0]}　{metricNames.map(k=>
                <span key={k}>{metrics[k]} {a[k]!=null&&b[k]!=null?delta(b[k],a[k]):'不可比'}　</span>)}</div>;
            })}
          </details>}
          <Overlays session={session} reference={reference} row={r}/>
        </>}
        <div className="band-controls">{ask('最近验证报告第'+r.number+'张差在哪里？')}</div>
      </details>)}
    </section>
    <details><summary>计算口径与限制</summary>
      各方案在相同有效范围计数。召回 TP/(TP+FN)，精确率 TP/(TP+FP)，IoU 为 TP/(TP+FP+FN)，背景误选率 FP/(FP+TN)。
      每项只合并全部方案可算的图。小区域按正式区域定大小，仅完整可评者计入。手绘与完整性依赖声明，外部使用史未知。不能外推实物或批次泛化与最终测试性能。
    </details>
    <div className="band-controls">{ask('只看最近验证报告漏掉的小目标')}{ask('最近验证报告为什么没有 IoU？')}</div>
  </>;
}

export default function BandValidationCard({session,reference,initial=false}:Props) {
  const [open,setOpen]=useState(initial);
  const [retry,setRetry]=useState(0);
  const [result,setResult]=useState<{key:string; card:Card}>();
  const [problem,setProblem]=useState('');
  const id=session.active?.id;
  const identity=JSON.stringify(session.workspace);
  const busy=session.state.busy || session.active?.request?.status==='running';
  const key=JSON.stringify([id,reference,identity,session.active?.history_watermark,retry]);
  const card=result?.key===key ? result.card : undefined;
  useEffect(()=>{
    setResult(undefined); setProblem('');
    if (!id || busy || !open) return;
    let live=true, timer:number|undefined;
    void agent.bandValidation(id,reference,JSON.parse(identity)).then(data=>{
      if (!live) return;
      if ('interrupted' in data) {setProblem(data.interrupted);return;}
      if ('images' in data) return;
      setResult({key,card:data});
      if (data.expires_in!=null) timer=window.setTimeout(()=>{
        setResult(undefined);setProblem('准备已过期，请重新准备。');
      },data.expires_in*1000);
    }).catch(()=>{if(live)setProblem('依据已变化、准备已失效或报告不可用，请核对会话和当前画布。');});
    return ()=>{live=false;window.clearTimeout(timer);};
  },[open,id,busy,reference,identity,key]);
  return <details className="band-trial validation-card" open={open} onToggle={e=>setOpen(e.currentTarget.open)}>
    <summary>{card?.grouping?(card.summary?(card.summary.included?'L3 分组开发验证 · 历史版本':'分组验证 · 无可比结果'):'分组验证准备'):
      card?.summary?(card.summary.included?'L2 逐图开发验证 · 历史版本':'开发验证 · 无可比结果'):'开发验证 · 准备与报告'}</summary>
    {busy ? <div role="status">正在核对输入或计算，等候回执…</div> : problem ?
      <div role="status">{problem}<button type="button" onClick={()=>setRetry(n=>n+1)}>重新读取</button></div> : card ? <>
      <div className="band-target">{scopes[card.scope]} · 前景 {card.label} · {card.level} 冻结方案 {card.origin?'继承自 '+card.origin:''}</div>
      <details open={card.stage==='prepare'}><summary>冻结参数 · {card.plans.map(p=>p.letter).join('、')}</summary>
        <div>{card.reading} · {card.mode} · 缩放 {card.scale}</div>
        {card.plans.map(p=><div key={p.letter}>{p.letter} · #{p.band} {p.wavelength}{card.unit} · {p.source} · {p.polarity==='bright'?'亮 >':'暗 ≤'} {p.threshold??'逐图 Otsu'} · 最小 {p.min_area} px · {p.fill?'填孔':'不填孔'}</div>)}
        <div>小标注区域 ≤ {card.limit} px，空间分辨率不同会影响实际大小。</div>
      </details>
      {card.summary?<Report session={session} reference={reference} card={card} summary={card.summary}/>:
        <Preparation key={key} session={session} card={card} reference={reference}/>}
    </>:'正在核对版本…'}
  </details>;
}
