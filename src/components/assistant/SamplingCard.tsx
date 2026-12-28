import {useEffect,useLayoutEffect,useRef,useState} from 'react';
import {open} from '@tauri-apps/plugin-dialog';
import {invoke} from '@tauri-apps/api/core';
import {join} from '@tauri-apps/api/path';
import type {AssistantSession} from './useSession';
import type {SendAction} from './ui-actions';
import {extractions} from './extraction-api';
import {spectralTables} from './spectral-table-api';
import {requestError} from './sse';

const methods={stride:'单像元',patch_mean:'完整块均值',region_mean:'区域均值',region_median:'区域中位数',eroded_mean:'腐蚀后均值',region_cluster:'区域聚类'};
type Spec={
  export_npz?:boolean;
  target_kind?:'classification'|'regression';
  method:keyof typeof methods;name:string;step:number;patch_size:number;seed:number;
  max_per_class:number|null;max_per_region:number|null;finite_spectrum:boolean;
  radius:number;minimum_retained_pixels:number;n_clusters:number;
  metric:'cosine'|'euclidean';representative:'mean'|'median';
  cube_ids?:string[]|null;image_refs?:string[]|null;annotation_refs?:string[]|null;
};
const stages={verify:'核验输入',extract:'提取光谱',publish:'保存与复核',export:'导出文件'};
type Progress={stage:keyof typeof stages;label:string;completed?:number;total?:number;unit?:string};
type Card={progress?:Progress;status:'review'|'running'|'succeeded'|'failed';review_token:string;spec:Spec;
  missing?:string;question?:string;exports?:{csv?:string;npz?:string};export_failed?:string[];
  target_rows?:{key:string;source_id:string;name:string;region:string;measurement_ref?:string}[];target_unit?:string|null;
  images:number;regions:number;classes:string[];external:boolean;error?:string;table_id?:string;
  shape?:number[];wavelengths?:number[];counts?:Record<string,number>;zero_removed?:number};
type SamplingAction={kind:'sampling_open'}|{kind:'sampling_cancel';review_token:string}|
  {kind:'sampling_confirm';review_token:string;ordinary_without_complete_batches:true;
    regression_targets?:Record<string,number>;target_unit?:string|null};

type Measurements={values:Record<string,string>;unit:string;check?:string[]};
type Pending={unit:string;byRegion:Map<string,string>;unchecked:Set<string>;sources:Set<string>;regions:Set<string>};
// Window memory only. A legacy card with no verifiable identity can only
// restore its own fields while that exact review is open.
const pendingMeasurements=new Map<string,Pending>();
export function reviewMeasurements(card:Card, edit?:Measurements, owner=''):Measurements{
  const rows=card.target_rows??[];
  const empty={values:{},unit:''};
  if(card.status!=='review'||card.spec.target_kind!=='regression'){
    pendingMeasurements.delete(owner);
    return empty;
  }
  const previous=pendingMeasurements.get(owner);
  const legacy=rows.every(row=>row.measurement_ref)?null:card.review_token;
  const source=(row:typeof rows[number])=>JSON.stringify([card.external,legacy,row.source_id]);
  const related=previous&&rows.some(row=>previous.sources.has(source(row)));
  const unit=edit?.unit??card.target_unit??(related?previous.unit:'');
  const ref=(row:typeof rows[number])=>JSON.stringify([source(row),row.measurement_ref??row.key]);
  const byRegion=new Map<string,string>();
  const values:Record<string,string>={};
  const check:string[]=[];
  const unchecked=new Set<string>();
  for(const row of rows){
    const id=ref(row);
    const value=edit?edit.values[row.key]:previous?.unit===unit?previous.byRegion.get(id):undefined;
    if(value!==undefined){values[row.key]=value;byRegion.set(id,value);}
    const needsCheck=edit?edit.check?.includes(row.key):
      previous?.unchecked.has(id)||previous?.byRegion.size&&row.measurement_ref&&
        (!previous.regions.has(id)||previous.unit!==unit);
    if(needsCheck){unchecked.add(id);check.push(row.key);}
  }
  if(edit)pendingMeasurements.set(owner,{unit,byRegion,unchecked,sources:new Set(rows.map(source)),regions:new Set(rows.map(ref))});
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

// Restore the latest export only when its original message is in this conversation.
export function shouldReadSampling(status:Card['status']|null|undefined,current?:Card['status'],hasAnchor=false){
  return current==='running'||!!status&&(status!=='succeeded'||(!current&&hasAnchor));
}

const readSampling=(session_id:string)=>extractions.call<{card:Card|null}>('current',{session_id,sampling:true});
const missing='未找到原采样方案，请核对当前对话或在项目光谱表中重新建卡。';

// A lost reply does not revoke a confirmation. Read the same review, never submit it twice.
export async function submitSampling(sid:string,action:SamplingAction){
  try{
    return await extractions.call<Card|{status:'cancelled'}>('prepare',{session_id:sid,ui_action:action});
  }catch(error){
    const code=(error as {error?:string})?.error;
    if(action.kind!=='sampling_confirm'||!['TRANSPORT','EXTRACTION_TIMEOUT','CSV_REVIEW_STALE'].includes(code??''))throw error;
    const current=await readSampling(sid).catch(()=>null);
    if(current?.card?.review_token===action.review_token&&current.card.status!=='review')return current.card;
    if(code==='CSV_REVIEW_STALE')throw error;
    throw new Error('尚未收到采样回执，采样可能仍在进行。请先核对当前方案和项目光谱表，勿重复提交。');
  }
}

export function useSampling(session:AssistantSession){
  const [current,setCurrent]=useState<{id:string;card:Card;hidden:boolean;buttonAfter?:string;restored?:boolean}|null>(null);
  const [busy,setBusy]=useState(false),[error,setError]=useState('');
  const [actError,setActError]=useState('');
  const [confirming,setConfirming]=useState(false);
  const version=useRef(0);
  const acting=useRef(false);
  const [location,setLocation]=useState(0);
  const epoch=session.selectionEpoch;
  const id=session.activeSessionId;
  const owner=JSON.stringify([session.projectId,id]);
  const card=current?.id===id?current?.card:undefined;
  const latest=useRef(current);
  useLayoutEffect(()=>{latest.current=current;},[current]);
  useEffect(()=>setActError(''),[session.selectionEpoch,card?.review_token,card?.status]);
  const notified=useRef(new Set<string>());
  useEffect(()=>{
    if(current?.restored&&card?.table_id)notified.current.add(card.table_id);
    else notifySamplingSuccess(card,notified.current,session.tableSaved);
  },[card,current?.restored,session.tableSaved]);
  const status=session.active?.workflow_state?.sampling;
  useEffect(()=>{
    acting.current=false;setBusy(false);setConfirming(false);setError('');setCurrent(null);setLocation(0);
    return ()=>{version.current++;};
  },[epoch]);
  function anchor(sid:string,next:Card){
    const saved=samplingStorage(sid,'anchor');
    const prefix=next.review_token+':';
    const after=saved?.startsWith(prefix)?saved.slice(prefix.length):undefined;
    return after&&!session.state.entries.some(row=>row.requestId===after)?'latest':after;
  }
  const hasAnchor=session.state.entries.some(row=>row.event==='step'&&row.data.status==='ok'&&
    row.data.tool==='experiments.sampling_presentation'&&!!row.data.result_summary.method);
  useEffect(()=>{
    if(!id||!session.enabled||(!confirming&&(busy||acting.current||!shouldReadSampling(status,card?.status,hasAnchor))))return;
    const ticket=version.current;
    let closed=false;
    let timer:ReturnType<typeof setTimeout>;
    const read=async()=>{
      try{
        const {card:next}=await readSampling(id);
        if(closed||ticket!==version.current||!session.isCurrentEpoch(session.selectionEpoch))return;
        if(confirming){
          setError('');
          // The confirmation POST owns the transition. Poll only its current progress.
          if(next?.progress&&next.review_token===card?.review_token){
            setCurrent(previous=>previous&&previous.card.review_token===next.review_token
              ? {...previous,card:{...previous.card,progress:next.progress}}:previous);
          }
          timer=setTimeout(read,1000);
          return;
        }
        if(!next){setCurrent(null);setError(missing);return;}
        const hidden=samplingStorage(id,'hidden');
        if(hidden && hidden!==next.review_token)samplingStorage(id,'hidden',null);
        setCurrent(previous=>({
          id,card:next,
          restored:next.status==='succeeded'&&!previous&&status==='succeeded',
          hidden:next.status!=='running'&&!next.progress && (hidden===next.review_token ||
            (previous?.id===id && previous.card.review_token===next.review_token && previous.hidden)),
          buttonAfter:anchor(id,next),
        }));
        setError('');
        if(next.status==='running'||next.progress)timer=setTimeout(read,1000);
        else if(status!==next.status)void session.refreshSession().catch(()=>{});
      }catch(e){
        if(!closed&&ticket===version.current){setError(requestError(e));timer=setTimeout(read,3500);}
      }
    };
    void read();
    return()=>{closed=true;clearTimeout(timer);};
  },[epoch,id,session.active,session.enabled,busy,confirming,card?.status,hasAnchor]);
  async function act(action:SamplingAction|'resume'|'open'){
    if(latest.current!==current||acting.current||card?.progress||!session.canSend||session.state.pending||!session.isCurrentEpoch(epoch))return;
    if(typeof action==='string'&&current&&card&&!error&&(!status||card.status===status)){
      samplingStorage(current.id,'hidden',null);
      if(current.hidden||current.restored)setCurrent({...current,hidden:false,restored:false});
      setLocation(n=>n+1);
      return;
    }
    acting.current=true;
    const ticket=++version.current;
    const valid=()=>session.isCurrentEpoch(epoch)&&ticket===version.current;
    setBusy(true);setError('');setActError('');
    try{
      if(action==='resume'&&!id)throw new Error(missing);
      const sid=await session.ensureSession();
      if(!valid())return;
      if(typeof action==='string'){
        const {card:existing}=await readSampling(sid);
        if(!valid())return;
        if(existing){
          samplingStorage(sid,'hidden',null);
          setCurrent({id:sid,card:existing,hidden:false,buttonAfter:anchor(sid,existing)});
          setLocation(n=>n+1);
          if(existing.status!==status)await session.refreshSession();
          return;
        }
        if(existing!==null||action==='resume'||status||card||error||samplingStorage(sid,'hidden')||samplingStorage(sid,'anchor')!==null)
          throw new Error(missing);
        action={kind:'sampling_open'};
      }
      if(action.kind==='sampling_confirm')setConfirming(true);
      const next=await submitSampling(sid,action);
      if(!valid())return;
      if(next.status==='cancelled'){
        samplingStorage(sid,'hidden',null);
        samplingStorage(sid,'anchor',null);
        pendingMeasurements.delete(owner);
        setCurrent(null);
        await session.refreshSession();
        return;
      }
      const buttonAfter=action.kind==='sampling_open'
        ? session.state.entries.at(-1)?.requestId??(session.state.entries.length?'latest':'') : current?.buttonAfter;
      samplingStorage(sid,'hidden',null);
      samplingStorage(sid,'anchor',buttonAfter===undefined?null:next.review_token+':'+buttonAfter);
      setCurrent({id:sid,card:next,hidden:false,buttonAfter});
      setLocation(n=>n+1);
      await session.refreshSession();
    }catch(e){if(valid())setActError(requestError(e));}
    finally{if(valid()){acting.current=false;setConfirming(false);setBusy(false);}}
  }
  function hide(){
    if(!current||latest.current!==current||current.id!==id||current.card.status==='running'||acting.current||!session.isCurrentEpoch(epoch))return;
    samplingStorage(current.id,'hidden',current.card.review_token);
    setCurrent({...current,hidden:true});
  }
  return {card,owner,busy,confirming,restored:current?.restored,error,actError,act,hide,location,
    status:confirming||card?.progress?'running':card?.status??status,hidden:!!current?.hidden,buttonAfter:current?.buttonAfter};
}
export type SamplingState=ReturnType<typeof useSampling>;

function title(s:Spec){
  if(s.method==='stride')return '单像元 · 步长 '+s.step;
  if(s.method==='patch_mean')return [s.patch_size+' × '+s.patch_size+' 无重叠均值',
    '每类'+(s.max_per_class?'最多 '+s.max_per_class+' 条':'不限'),
    s.max_per_region?'每区域最多 '+s.max_per_region+' 条':''].filter(Boolean).join(' · ');
  if(s.method==='region_cluster')return '每区域 '+s.n_clusters+' 簇 · '+(s.metric==='cosine'?'余弦':'欧氏')+' · '+(s.representative==='mean'?'均值':'中位数');
  if(s.method==='eroded_mean')return '腐蚀后均值 · 半径 '+s.radius+' · 至少保留 '+s.minimum_retained_pixels+' 像元';
  return methods[s.method]+' · 每区域 1 条';
}

const samplingOptions=[
  ['单像元','按步长取谱，默认步长为 1','单像元采样，步长 2'],
  ['无重叠块均值','边长为奇数（≥ 3），可设每类或每区域上限','5×5 块均值，每类最多 4000 条'],
  ['每区域一条','可选均值、中位数或腐蚀后均值','每个区域取一条平均光谱'],
  ['区域聚类','指定每个区域的簇数 K，至少 2 簇','每个区域聚成 5 簇'],
];

export function SamplingGuide({exportNpz}:{exportNpz?:boolean}){
  return <div className="sampling-guide">
    <table aria-label="请选择取谱方式">
      <thead><tr><th scope="col">取谱方式</th><th scope="col">参数说明</th><th scope="col">回复示例</th></tr></thead>
      <tbody>{samplingOptions.map(([method,options,example])=><tr key={method}>
        <th scope="row">{method}</th><td>{options}</td><td>{example}</td>
      </tr>)}</tbody>
    </table>
    <small>{exportNpz?'将保存 CSV 和 NPZ 至项目导出目录。':'默认保存 CSV 到项目导出目录。如需 NPZ，可在回复中加上“同时保存 NPZ”。'}</small>
  </div>;
}

function SamplingProgress({progress}:{progress?:Progress}){
  const phase=progress?.stage??'verify';
  const step=Object.keys(stages).indexOf(phase);
  const {label='正在核对采样请求',completed,total,unit}=progress??{};
  const measured=completed!==undefined&&total!==undefined&&total>0;
  return <div className="sampling-progress">
    <ol aria-label="采样阶段">{Object.entries(stages).map(([key,name],i)=>
      <li key={key} aria-current={key===phase?'step':undefined} className={i<step?'complete':''}>
        {i<step?'✓':i+1} {name}
      </li>)}</ol>
    <div role="status">{label}
      {measured&&<strong>{completed} / {total} {unit}</strong>}</div>
    <progress aria-label={label} max={measured?total:undefined} value={measured?completed:undefined}/>
  </div>;
}

export default function SamplingCard({card,confirming,sessionId,canTrain=true,newChat,owner='',disabled,act,send,onHide,actError,onViewer}:{
  confirming?:boolean;sessionId?:string;canTrain?:boolean;newChat?:boolean;
  owner?:string;onViewer?:(target:import('./WorkViewer').ViewerTarget)=>void;actError?:string;onHide:()=>void;card:Card;disabled:boolean;act:SamplingState['act'];send:SendAction}){
  const {review_token,spec:s,table_id}=card;
  const running=card.status==='running'||(card.status==='review'&&(confirming||!!card.progress));
  const [saving,setSaving]=useState(false);
  const [error,setError]=useState('');
  const [saved,setSaved]=useState('');
  const [{values,unit,check},setMeasurements]=useState(()=>reviewMeasurements(card,undefined,owner));
  // Retire obsolete matches once the replacement review has actually mounted.
  useEffect(()=>{
    if(card.status!=='review'||check?.length)reviewMeasurements(card,{values,unit,check},owner);
  },[owner,review_token,card.status]);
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
  async function saveCopy(){
    if(!table_id||saving)return;
    setSaving(true);setError('');setSaved('');
    try{
      const directory=await open({directory:true,multiple:false,title:'选择光谱导出目录'});
      if(!directory)return;
      const stem=(s.name.replace(/[\\/:*?"<>|\x00-\x1f]/g,'_').trim().slice(0,60)||'标注光谱')+'-'+table_id.slice(0,8);
      const paths:string[]=[];
      for(const ext of s.export_npz?['csv','npz']:['csv']){
        const file=await join(directory,stem+'.'+ext);
        await spectralTables.download(table_id,ext==='csv'?'readable.csv':'data.npz',file);
        paths.push(file);
        setSaved('已另存至 '+paths.join('、'));
      }
    }catch(e){
      setError(typeof e==='string'?'无法另存。请检查目录权限，或重启更新后的桌面端再试。':requestError(e));
    }finally{setSaving(false);}
  }
  async function showFolder(){
    try{
      setError('');
      await invoke('open_sampling_directory',{sessionId,tableId:table_id});
    }catch{
      setError('无法打开导出目录，请核对文件位置或重启更新后的桌面端。');
    }
  }
  return <section className="draft-review sampling-card" aria-label="光谱采样方案">
    <header><strong>光谱采样 · {running?'执行中':{review:card.missing?'待补充':'待确认',running:'执行中',succeeded:'已完成',failed:'失败'}[card.status]}</strong>
      <span>{card.external?'外部 ENVI + JSON':card.spec.cube_ids?'指定图片的已保存标注':'项目全部已保存标注'} · {card.images} {card.external?'对':'张'}</span>
      {!running&&<button type="button" onClick={onHide}
        title={card.status==='succeeded'&&table_id?'可在项目光谱表中查看和下载':'可从项目光谱表重新打开采样卡'}>隐藏</button>}</header>
    <p>{card.regions} 个有效区域 · {card.classes.join('、')}</p>
    {card.status==='review'&&!running?<fieldset disabled={disabled}>
      {card.missing==='method'?<SamplingGuide exportNpz={s.export_npz}/>:card.missing?<p role="status">{card.question}</p>:<>
        <dl className="sampling-facts">
          <dt>取谱</dt><dd>{title(s)}
            {['patch_mean','region_cluster'].includes(s.method)&&' · 种子 '+s.seed}
            {['patch_mean','region_cluster','eroded_mean'].includes(s.method)&&s.finite_spectrum&&' · 跳过含异常值的光谱或块'}</dd>
          <dt>保存</dt><dd>{s.name} · {regression?'连续实测值回归':'分类'} · 项目光谱表 + CSV{s.export_npz?' + NPZ':''}</dd>
        </dl>
        <small>按原图分组，采集批次与实物关系未知。确认后按普通表保存到项目，文件自动写入项目导出目录，可另存到其他位置。</small>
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
      </>}
      <div className="work-actions">
        {!card.missing&&<button className="draft-primary" disabled={regression&&!targets} onClick={()=>void act({kind:'sampling_confirm',review_token,
          ordinary_without_complete_batches:true,...(targets?{regression_targets:targets,target_unit:unit.trim()||null}:{})})}>确认执行采样</button>}
        <button onClick={()=>void act({kind:'sampling_cancel',review_token})}>取消采样</button>
      </div>
    </fieldset>:<p>{card.spec.name} · {title(card.spec)}</p>}
    {running&&<SamplingProgress progress={card.progress}/>}
    {card.error&&<p role="alert">{card.error}</p>}
    {card.status==='succeeded'&&table_id&&card.shape&&<>
      <strong>{card.shape[0]} 条光谱 × {card.shape[1]} 波段</strong>
      <p>光谱行数不代表独立实物数。项目表编号 <span title={table_id}>{table_id.slice(0,8)}</span></p>
      <p>{card.wavelengths?card.wavelengths.join('–')+' nm':'未声明物理波长'} · {regression?'连续目标回归'+(card.target_unit?' · '+card.target_unit:''):'分类 · '+Object.entries(card.counts??{}).map(([name,n])=>name+' '+n).join(' · ')}</p>
      {!!card.zero_removed&&<p>余弦聚类剔除 {card.zero_removed} 个零范数像元。</p>}
      {Object.values(card.exports??{}).map(path=><p className="sampling-path" key={path}>已保存至 <span>{path}</span></p>)}
      {!!card.export_failed?.length&&<p role="alert">项目光谱表已保存，{card.export_failed.join('、')} 导出失败。请另存到可写目录，无需重新采样。</p>}
      <div className="work-actions">
        {sessionId&&(card.exports?.csv||card.exports?.npz)&&<button onClick={()=>void showFolder()}>打开所在文件夹</button>}
        <button disabled={saving} onClick={()=>void saveCopy()}>{saving?'正在另存…':'另存到其他目录'}</button>
        {onViewer&&<button type="button" onClick={()=>onViewer({kind:'spectral_table',tableId:table_id,name:card.spec.name})}>查看提取数据</button>}
        <button disabled={disabled||!canTrain} onClick={()=>void send({kind:'csv_start_training',table_id})}>用此表新建训练方案{newChat?'（新对话）':''}</button>
        <button disabled={disabled} onClick={()=>void send({kind:'data_profile_run',source_kind:'project_csv',table_id})}>查看数据分布</button>
      </div>
    </>}
    {actError&&!running&&card.status==='review'&&<p role="alert">{actError}</p>}
    {saved&&<p role="status">{saved}</p>}
    {error&&<p role="alert">{error}</p>}
  </section>;
}
