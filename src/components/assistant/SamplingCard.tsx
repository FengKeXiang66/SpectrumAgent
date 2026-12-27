import {useEffect,useRef,useState} from 'react';
import {save} from '@tauri-apps/plugin-dialog';
import type {AssistantSession} from './useSession';
import type {SendAction} from './ui-actions';
import {extractions} from './extraction-api';
import {spectralTables} from './spectral-table-api';
import {requestError} from './sse';

const methods={stride:'单像元',patch_mean:'完整块均值',region_mean:'区域均值',region_median:'区域中位数',eroded_mean:'腐蚀后均值',region_cluster:'区域聚类'};
type Spec={
  target_kind?:'classification'|'regression';
  method:keyof typeof methods;name:string;step:number;patch_size:number;seed:number;
  max_per_class:number|null;max_per_region:number|null;finite_spectrum:boolean;
  radius:number;minimum_retained_pixels:number;n_clusters:number;
  metric:'cosine'|'euclidean';representative:'mean'|'median';
  cube_ids?:string[]|null;image_refs?:string[]|null;annotation_refs?:string[]|null;
};
type Card={status:'review'|'running'|'succeeded'|'failed';review_token:string;spec:Spec;
  target_rows?:{key:string;source_id:string;name:string;region:string;measurement_ref?:string}[];target_unit?:string|null;
  images:number;regions:number;classes:string[];external:boolean;error?:string;table_id?:string;
  shape?:number[];wavelengths?:number[];counts?:Record<string,number>;zero_removed?:number};
type SamplingAction={kind:'sampling_open'}|{kind:'sampling_update';spec:Spec;review_token:string}|
  {kind:'sampling_confirm';review_token:string;ordinary_without_complete_batches:true;
    regression_targets?:Record<string,number>;target_unit?:string|null};

type Measurements={values:Record<string,string>;unit:string;check?:string[]};
type Pending={unit:string;byRegion:Map<string,string>;unchecked:Set<string>;sources:Set<string>};
// Window memory only. A legacy card with no verifiable identity can only
// restore its own fields while that exact review is open.
const pendingMeasurements=new Map<string,Pending>();
export function reviewMeasurements(card:Card, edit?:Measurements, owner=''):Measurements{
  const rows=card.target_rows??[];
  const key=JSON.stringify([owner,card.external,rows.every(row=>row.measurement_ref)?null:card.review_token]);
  const empty={values:{},unit:''};
  if(card.status!=='review'){
    pendingMeasurements.delete(key);
    return empty;
  }
  if(card.spec.target_kind!=='regression')return empty;
  const previous=pendingMeasurements.get(key);
  const related=previous&&rows.some(row=>previous.sources.has(row.source_id));
  const unit=edit?.unit??card.target_unit??(related?previous.unit:'');
  const ref=(row:typeof rows[number])=>JSON.stringify([row.source_id,row.measurement_ref??row.key]);
  const byRegion=new Map<string,string>();
  const values:Record<string,string>={};
  const check:string[]=[];
  const unchecked=new Set<string>();
  for(const row of rows){
    const id=ref(row);
    const value=edit?edit.values[row.key]:previous?.unit===unit?previous.byRegion.get(id):undefined;
    if(value!==undefined){values[row.key]=value;byRegion.set(id,value);}
    const needsCheck=edit?edit.check?.includes(row.key):
      previous?.unchecked.has(id)||value===undefined&&previous?.byRegion.size&&row.measurement_ref;
    if(needsCheck){unchecked.add(id);check.push(row.key);}
  }
  if(edit)pendingMeasurements.set(key,{unit,byRegion,unchecked,sources:new Set(rows.map(row=>row.source_id))});
  return {values,unit,...(check.length?{check}:{})};
}

export function measuredTargets(card:Card, values:Record<string,string>){
  const rows=card.target_rows??[];
  if(!rows.length||rows.length!==card.regions||new Set(rows.map(r=>r.key)).size!==rows.length)return null;
  const result:Record<string,number>={};
  for(const row of rows){
    const raw=values[row.key]?.trim();
    if(!raw||!Number.isFinite(Number(raw))||Math.abs(Number(raw))>Number.MAX_SAFE_INTEGER)return null;
    result[row.key]=Number(raw);
  }
  return result;
}

function samplingStorage(id:string, field:'hidden'|'anchor', value?:string|null){
  const key='spectrumagent.sampling-'+field+'.'+id;
  try {
    if(value===undefined)return sessionStorage.getItem(key);
    if(value===null)sessionStorage.removeItem(key);
    else sessionStorage.setItem(key,value);
  } catch { /* Keep the current view usable when storage is unavailable. */ }
  return null;
}

export function notifySamplingSuccess(card:Card|undefined, notified:Set<string>, saved:(id:string)=>void){
  if(card?.status!=='succeeded'||!card.table_id||notified.has(card.table_id))return;
  notified.add(card.table_id);
  saved(card.table_id);
}

// A completed table stays in the project. Only finish a live poll in this view.
export function shouldReadSampling(status:Card['status']|null|undefined,current?:Card['status']){
  return current==='running'||!!status&&status!=='succeeded';
}

export function useSampling(session:AssistantSession){
  const [current,setCurrent]=useState<{id:string;card:Card;hidden:boolean;buttonAfter?:string}|null>(null);
  const [busy,setBusy]=useState(false),[error,setError]=useState('');
  const [actError,setActError]=useState('');
  const version=useRef(0);
  const id=session.activeSessionId;
  const owner=JSON.stringify([session.projectId,id]);
  const card=current?.id===id?current?.card:undefined;
  useEffect(()=>setActError(''),[session.selectionEpoch,card?.review_token]);
  const notified=useRef(new Set<string>());
  useEffect(()=>notifySamplingSuccess(card,notified.current,session.tableSaved),[card,session.tableSaved]);
  const status=session.active?.workflow_state?.sampling;
  useEffect(()=>{version.current++;setBusy(false);setError('');setCurrent(null);},[session.selectionEpoch]);
  useEffect(()=>{
    if(!id||busy||!session.enabled||!shouldReadSampling(status,card?.status))return;
    const ticket=++version.current;
    let timer:ReturnType<typeof setTimeout>;
    const read=async()=>{
      try{
        const result=await extractions.call<{card:Card|null}>('current',{session_id:id,sampling:true});
        if(ticket!==version.current||!session.isCurrentEpoch(session.selectionEpoch))return;
        const next=result.card;
        const anchor=samplingStorage(id,'anchor');
        const prefix=next?.review_token+':';
        let buttonAfter=anchor?.startsWith(prefix)?anchor.slice(prefix.length):undefined;
        if(next?.status==='succeeded' && card?.status==='running' && next.review_token===card.review_token &&
          buttonAfter && !session.state.entries.some(row=>row.requestId===buttonAfter))buttonAfter='latest';
        if(next?.status==='succeeded'&&buttonAfter===undefined&&
          !session.state.entries.some(row=>row.event==='step'&&row.data.tool==='experiments.sampling_presentation')){
          buttonAfter=session.state.entries.at(-1)?.requestId??'';
        }
        const hidden=samplingStorage(id,'hidden');
        if(next && hidden && hidden!==next.review_token)samplingStorage(id,'hidden',null);
        setCurrent(previous=>next?{
          id,card:next,
          hidden:next.status!=='running' && (hidden===next.review_token ||
            (previous?.id===id && previous.card.review_token===next.review_token && previous.hidden)),
          buttonAfter,
        }:null);
        setError('');
        if(result.card?.status==='running')timer=setTimeout(read,1000);
        else if(status!==result.card?.status)void session.refreshSession().catch(()=>{});
      }catch(e){
        if(ticket===version.current){setError(requestError(e));timer=setTimeout(read,3500);}
      }
    };
    void read();
    return()=>{version.current++;clearTimeout(timer);};
  },[id,session.active,session.enabled,busy,card?.status]);
  async function act(ui_action:SamplingAction){
    if(busy||!session.canSend||session.state.pending)return;
    const epoch=session.currentEpoch();
    version.current++;
    setBusy(true);setError('');setActError('');
    try{
      const sid=await session.ensureSession();
      if(!session.isCurrentEpoch(epoch))return;
      const next=await extractions.call<Card>('prepare',{session_id:sid,ui_action});
      if(ui_action.kind==='sampling_confirm')reviewMeasurements(next,undefined,owner);
      if(session.isCurrentEpoch(epoch)){
        const buttonAfter=ui_action.kind==='sampling_open'
          ? session.state.entries.at(-1)?.requestId??(session.state.entries.length?'latest':'') : current?.buttonAfter;
        samplingStorage(sid,'hidden',null);
        samplingStorage(sid,'anchor',buttonAfter===undefined?null:next.review_token+':'+buttonAfter);
        setCurrent({id:sid,card:next,hidden:false,buttonAfter});
        await session.refreshSession();
      }
    }catch(e){if(session.isCurrentEpoch(epoch))setActError(requestError(e));}
    finally{if(session.isCurrentEpoch(epoch))setBusy(false);}
  }
  function hide(){
    if(!current||current.id!==id||current.card.status==='running'||busy)return;
    samplingStorage(current.id,'hidden',current.card.review_token);
    setCurrent({...current,hidden:true});
  }
  return {card,owner,busy,error,actError,act,hide,hidden:!!current?.hidden,buttonAfter:current?.buttonAfter};
}
export type SamplingState=ReturnType<typeof useSampling>;

export function validSpec(s:Spec){
  const int=(n:number,min=1)=>Number.isSafeInteger(n)&&n>=min;
  return !!s.name.trim()&&s.name.length<=100&&int(s.step)&&int(s.patch_size,3)&&s.patch_size%2===1&&
    int(s.n_clusters,2)&&int(s.radius)&&int(s.minimum_retained_pixels)&&int(s.seed,0)&&s.seed<=4294967295&&
    [s.max_per_class,s.max_per_region].every(n=>n===null||int(n));
}
const modes=['像元级','区域代表谱','聚类采样'];
export function samplingMode(method:Spec['method']){
  return method==='region_cluster'?2:method.startsWith('region_')||method==='eroded_mean'?1:0;
}
function title(s:Spec){
  if(s.method==='patch_mean')return s.patch_size+' × '+s.patch_size+' 无重叠均值';
  if(s.method==='stride')return '单像元 · 步长 '+s.step;
  if(s.method==='region_cluster')return '每区域 '+s.n_clusters+' 簇 · '+(s.metric==='cosine'?'余弦':'欧氏')+' · '+(s.representative==='mean'?'均值':'中位数');
  return methods[s.method];
}
export async function saveSamplingTable(name:string,tableId:string,filename:string,
  choose=save,write=spectralTables.download){
  const csv=filename==='readable.csv';
  const defaultPath=name.trim()?name+(csv?'-wavelengths.csv':'.npz'):filename;
  const destination=await choose({defaultPath});
  if(!destination)return '';
  await write(tableId,filename,destination);
  return csv?'已保存通用 CSV。':'已保存标准 NPZ。';
}

export default function SamplingCard({card,owner='',disabled,act,send,onHide,actError,onViewer}:{
  owner?:string;onViewer?:(target:import('./WorkViewer').ViewerTarget)=>void;actError?:string;onHide:()=>void;card:Card;disabled:boolean;act:SamplingState['act'];send:SendAction}){
  const [s,setSpec]=useState(card.spec),[ordinary,setOrdinary]=useState(false),[error,setError]=useState('');
  const [saved,setSaved]=useState('');
  const [{values,unit,check},setMeasurements]=useState(()=>reviewMeasurements(card,undefined,owner));
  // Retire obsolete matches once the replacement review has actually mounted.
  useEffect(()=>{
    if(check?.length)reviewMeasurements(card,{values,unit,check},owner);
  },[owner,card.review_token]);
  const changeMeasurements=(edit:Measurements)=>setMeasurements(reviewMeasurements(card,edit,owner));
  function changeUnit(next:string){
    const affected=Object.keys(values).filter(key=>values[key]?.trim());
    if(unit.trim()&&affected.length&&unit.trim()!==next.trim()){
      changeMeasurements({values,unit:next,check:[...new Set([...(check??[]),...affected])]});
    }else changeMeasurements({values,unit:next,check});
  }
  const regression=s.target_kind==='regression';
  const targets=regression&&!check?.length?measuredTargets(card,values):null;
  const unitChecks=check?.filter(key=>values[key]?.trim())??[];
  const mode=samplingMode(s.method);
  const dirty=JSON.stringify(s)!==JSON.stringify(card.spec);
  const update=(change:Partial<Spec>)=>setSpec({...s,...change});
  const table_id=card.table_id;
  const review_token=card.review_token;
  const field=(key:'step'|'patch_size'|'radius'|'minimum_retained_pixels'|'seed'|'n_clusters'|'max_per_region'|'max_per_class',label:string,min=1)=>
    <label>{label}<input type="number" min={min} step={key==='patch_size'?2:1} value={s[key]??''}
      placeholder={key.startsWith('max_')?'不限':undefined}
      onChange={e=>update({[key]:e.target.value===''?null:e.target.valueAsNumber})}/></label>;
  async function download(filename:string){
    try{
      setError('');
      setSaved('');
      if(table_id)setSaved(await saveSamplingTable(card.spec.name,table_id,filename));
    }catch(e){setError(requestError(e));}
  }
  return <section className="draft-review sampling-card" aria-label="光谱采样方案">
    <header><strong>光谱采样 · {{review:'待确认',running:'执行中',succeeded:'已完成',failed:'失败'}[card.status]}</strong>
      <span>{card.external?'外部 ENVI + JSON':card.spec.cube_ids?'指定图片的已保存标注':'项目全部已保存标注'} · {card.images} {card.external?'对':'张'}</span>
      {card.status!=='running'&&<button type="button" onClick={onHide}
        title="隐藏后仍可在「项目光谱表」页签查看、下载或建模">隐藏</button>}</header>
    <p>{card.regions} 个有效区域 · {card.classes.join('、')}</p>
    {card.status==='review' && !card.external && !card.spec.cube_ids && <small>按项目取谱，不受当前批次或训练勾选限制。确认后生成项目光谱表。</small>}
    {card.status==='review'?<fieldset disabled={disabled}>
      <div className="sample-modes">{modes.map((label,i)=><button type="button" key={label} aria-pressed={mode===i}
        onClick={()=>{if(mode!==i)update({method:(['stride','region_mean','region_cluster'] as const)[i]});}}>
        {label}<small>{['1×1 / 3×3 / 5×5','每区域 1 条','每区域 K 条'][i]}</small></button>)}</div>
      <div className="sample-fields">
        <label>项目表名<input maxLength={100} value={s.name} onChange={e=>update({name:e.target.value})}/></label>
        <label>目标类型<select value={s.target_kind??'classification'}
          onChange={e=>update({target_kind:e.target.value as Spec['target_kind']})}>
          <option value="classification">分类标签</option><option value="regression">连续实测值回归</option>
        </select></label>
        {mode===0&&<>
          <label>空间范围<select value={s.method} onChange={e=>update({method:e.target.value as Spec['method']})}>
            <option value="stride">1×1 单像元</option><option value="patch_mean">无重叠完整块</option></select></label>
          {s.method==='stride'?field('step','采样步长（像元）'):<>{field('patch_size','奇数边长（像元）',3)}
            {field('max_per_region','每区域上限（条）')}{field('max_per_class','每类上限（条）')}</>}
        </>}
        {mode===1&&<><label>代表谱<select value={s.method} onChange={e=>update({method:e.target.value as Spec['method']})}>
          <option value="region_mean">均值</option><option value="region_median">中位数</option><option value="eroded_mean">腐蚀后均值</option></select></label>
          {s.method==='eroded_mean'&&<>{field('radius','腐蚀半径（像元）')}{field('minimum_retained_pixels','至少保留像元')}</>}</>}
        {mode===2&&<>{field('n_clusters','每区域簇数 K',2)}
          <label>聚类距离<select value={s.metric} onChange={e=>update({metric:e.target.value as Spec['metric']})}>
            <option value="cosine">余弦方向</option><option value="euclidean">欧氏距离</option></select></label>
          <label>原始谱代表值<select value={s.representative} onChange={e=>update({representative:e.target.value as Spec['representative']})}>
            <option value="mean">均值</option><option value="median">中位数</option></select></label></>}
        {(s.method==='patch_mean'||mode===2)&&field('seed','随机种子（≥ 0 整数）',0)}
      </div>
      {['patch_mean','region_cluster','eroded_mean'].includes(s.method)&&<label title="过滤含 NaN 或 ±Inf 的无效像元或谱线，避免影响均值或聚类结果"><input type="checkbox" checked={s.finite_spectrum}
        onChange={e=>update({finite_spectrum:e.target.checked})}/>跳过异常值光谱（NaN / 无穷大{s.method==='patch_mean'?'，块内含异常则整块跳过':''}）</label>}
      <p>{title(s)} · 仅采集最终有效标注区域，按原图分组。</p>
      {dirty?<><button className="draft-primary" disabled={!validSpec(s)} onClick={()=>void act({kind:'sampling_update',spec:s,review_token})}>应用修改并核对</button>
        {!validSpec(s)&&<p role="alert">请检查表名和整数范围，块边长须为 ≥ 3 的奇数。</p>}</>:<>
        {regression&&<>
          <p>每个区域填写一个实测值。同一窗口内，调整取谱参数会保留可核对的值和单位。</p>
          {!!check?.length&&<p role="status">有 {check.length} 个区域的来源、范围或单位需要核对，请检查标记项。</p>}
          {!!unitChecks.length&&<button type="button" onClick={()=>changeMeasurements({
            values,unit,check:check?.filter(key=>!values[key]?.trim())
          })}>已核对单位，沿用 {unitChecks.length} 个实测值</button>}
          <label>实测单位<input value={unit} maxLength={40} placeholder="未知可留空" onChange={e=>changeUnit(e.target.value)}/></label>
          <div className="sample-fields" style={{maxHeight:'18rem',overflowY:'auto'}}>
            {card.target_rows?.map(row=><label key={row.key}>
              {row.name} · {row.source_id.slice(0,8)} · {row.region}{check?.includes(row.key)&&' · 待核对'}
              <input required type="number" step="any" value={values[row.key]??''}
                onChange={e=>changeMeasurements({unit,values:{...values,[row.key]:e.target.value},check:check?.filter(id=>id!==row.key)})}/>
            </label>)}
          </div>
          {!targets&&<p role="status">请核对全部区域的实测值。</p>}
        </>}
        <label><input type="checkbox" checked={ordinary} onChange={e=>setOrdinary(e.target.checked)}/>确认按普通表保存，采集批次与实物关系未知</label>
        <button className="draft-primary" disabled={!ordinary||(regression&&!targets)} onClick={()=>void act({kind:'sampling_confirm',review_token,
          ordinary_without_complete_batches:true,...(targets?{regression_targets:targets,target_unit:unit.trim()||null}:{})})}>确认执行采样</button>
      </>}
    </fieldset>:<p>{card.spec.name} · {title(card.spec)}</p>}
    {card.status==='running'&&<p role="status"><progress/> 正在核验、取谱并发布项目表…</p>}
    {card.error&&<p role="alert">{card.error}</p>}
    {table_id&&card.shape&&<>
      <strong>{card.shape[0]} 条光谱 × {card.shape[1]} 波段</strong>
      <p>光谱行数不代表独立实物数。项目表编号 {table_id}</p>
      <p>{card.wavelengths?card.wavelengths.join('–')+' nm':'未声明物理波长'} · {regression?'连续目标回归'+(card.target_unit??''):Object.entries(card.counts??{}).map(([name,n])=>name+' '+n).join(' · ')}</p>
      {!!card.zero_removed&&<p>余弦聚类剔除 {card.zero_removed} 个零范数像元。</p>}
      <div className="work-actions">
        {card.status==='succeeded'&&onViewer&&<button type="button" onClick={()=>onViewer({kind:'spectral_table',tableId:table_id,name:card.spec.name})}>查看提取数据</button>}
        <button onClick={()=>void download('readable.csv')}>下载通用 CSV（波长表头）</button>
        <button onClick={()=>void download('data.npz')}>下载标准 NPZ</button>
        <button disabled={disabled} onClick={()=>void send({kind:'csv_start_training',table_id})}>用此表新建训练方案</button>
        <button disabled={disabled} onClick={()=>void send({kind:'data_profile_run',source_kind:'project_csv',table_id})}>查看数据分布与类间差异</button>
      </div>
    </>}
    {actError&&<p role="alert">{actError}</p>}
    {saved&&<p role="status">{saved}</p>}
    {error&&<p role="alert">{error}</p>}
  </section>;
}
