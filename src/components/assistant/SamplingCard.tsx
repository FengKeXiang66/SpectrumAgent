import {useEffect,useLayoutEffect,useRef,useState} from 'react';
import {open} from '@tauri-apps/plugin-dialog';
import {invoke} from '@tauri-apps/api/core';
import {join} from '@tauri-apps/api/path';
import type {AssistantSession} from './useSession';
import type {SendAction} from './ui-actions';
import {extractions} from './extraction-api';
import {spectralTables} from './spectral-table-api';
import {requestError} from './sse';
import {purposeLabels,type SamplingPurpose} from './SamplingGoals';

import PatchPreview,{type PatchPlan} from './PatchPreview';

const methods={stride:'单像元',patch_mean:'完整块均值',region_mean:'区域均值',region_median:'区域中位数',eroded_mean:'腐蚀后均值',region_cluster:'区域聚类'};
type Spec={
  purpose?:SamplingPurpose|null;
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
  measurement_pending?:boolean;patch_preview?:PatchPlan;estimated_rows?:number;class_sources?:Record<string,number>;supplied?:string[];
  missing?:string;question?:string;exports?:{csv?:string;npz?:string};export_failed?:string[];
  target_rows?:{key:string;source_id:string;name:string;region:string;measurement_ref?:string}[];target_unit?:string|null;
  images:number;regions:number;classes:string[];external:boolean;error?:string;table_id?:string;
  shape?:number[];wavelengths?:number[];counts?:Record<string,number>;zero_removed?:number};
type SamplingAction={kind:'sampling_open'}
  |({kind:'sampling_start';purpose:SamplingPurpose;images:number}&({intake_id:string}|{cube_ids:string[]}))
  |{kind:'sampling_update';review_token:string;spec:Partial<Spec>}|{kind:'sampling_cancel';review_token:string}|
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
  if(!rows.length||rows.length!==(card.patch_preview?.covered??card.regions)||new Set(rows.map(r=>r.key)).size!==rows.length)return null;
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
  const hasAnchor=(!!id&&samplingStorage(id,'anchor')!==null)||session.state.entries.some(row=>row.event==='step'&&row.data.status==='ok'&&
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
      const buttonAfter=(action.kind==='sampling_open'||action.kind==='sampling_start')
        ? session.state.entries.at(-1)?.requestId??(session.state.entries.length?'latest':'') : current?.buttonAfter;
      samplingStorage(sid,'hidden',null);
      samplingStorage(sid,'anchor',buttonAfter===undefined?null:next.review_token+':'+buttonAfter);
      setCurrent({id:sid,card:next,hidden:false,buttonAfter});
      setLocation(n=>n+1);
      await session.refreshSession();
    }catch(e){
      if(valid()){
        setActError(requestError(e));
        if((e as {error?:string})?.error==='CSV_REVIEW_STALE')void session.refreshSession().catch(()=>{});
      }
    }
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
  ['无重叠块均值','自动推荐奇数边长，可设每类或每区域上限','推荐分块大小，先预览'],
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

export function changeSampling(card:Card, patch:Partial<Spec>):SamplingAction {
  const spec={...card.spec,...patch};
  // Limits apply to complete blocks only. Never send an inactive cap.
  if(spec.method!=='patch_mean'){
    spec.max_per_class=null;
    spec.max_per_region=null;
  }
  // The service returns schema defaults too. Sending them back would silently
  // answer a future question about block size or cluster count.
  const chosen=new Set([...(card.supplied??Object.keys(spec)),...Object.keys(patch),
    'method','cube_ids','image_refs','annotation_refs','target_kind','purpose','name','export_npz']);
  return {kind:'sampling_update',review_token:card.review_token,
    spec:Object.fromEntries(Object.entries(spec).filter(([key])=>chosen.has(key)))};
}

function SamplingChoices({card,change}:{card:Card;change:(patch:Partial<Spec>)=>void}){
  const s=card.spec;
  const regression=s.target_kind==='regression';
  const capped=!!(s.max_per_class||s.max_per_region);
  const goalButtons=(['classify','inspect','export'] as const).map(goal=>
    goal==='classify'&&card.classes.length<2?null:
      <button type="button" key={goal} aria-pressed={s.purpose===goal}
        onClick={()=>change({purpose:goal,...(card.missing==='method'?{method:'region_mean'}:{})})}>
        {purposeLabels[goal]}</button>);
  const alternative=(method:Spec['method'],label:string,options:Partial<Spec>={})=>
    <button type="button" onClick={()=>change({method,...options})}>{label}</button>;
  if(card.missing==='patch_size'||card.missing==='n_clusters'){
    const patch=card.missing==='patch_size';
    return <><p role="status">{card.question}</p>
      <div className="work-actions">{(patch?[3,5,7]:[2,3,5]).map(n=>
        <button type="button" key={n} onClick={()=>change(patch?{patch_size:n}:{n_clusters:n})}>
          {patch?n+' × '+n:n+' 簇'}</button>)}</div></>;
  }
  const waiting=card.missing==='method';
  const method=capped?'patch_mean':'region_mean';
  const explicitBlock=card.supplied?.includes('patch_size');
  const patchSize=explicitBlock?s.patch_size:undefined;
  const recommended=capped?(patchSize?patchSize+' × '+patchSize+' 块均值':'智能分块'):'区域均值';
  return <>
    {waiting && <>
      <strong>{regression?'每个区域对应一个实测值，建议先取平均光谱。':capped?
        '已设置采样上限，建议按完整小块取均值。':'想用这些光谱做什么？'}</strong>
      {!capped&&<small>建议每个标注区域取一条平均光谱，预计 {card.regions} 条。</small>}
      <div className="work-actions">
        {regression||s.purpose||capped?
          <button type="button" className="draft-primary" onClick={()=>change({method,...(capped?{patch_size:patchSize}:{})})}>预览{recommended}</button>:
          goalButtons}
      </div>
    </>}
    {s.method!=='patch_mean'&&!capped&&<div className="work-actions">
      <button type="button" onClick={()=>change({method:'patch_mean',patch_size:undefined})}>智能分块预览</button>
      <small>自动推荐块大小，先看能取多少条光谱。</small>
    </div>}
    <details className="sampling-options">
      <summary>{waiting?'请选择取谱方式或查看示例':'调整取谱方式和导出格式'}</summary>
      {!waiting&&!regression&&<div className="work-actions" role="group" aria-label="更换分析目标">{goalButtons}</div>}
      <div className="work-actions">
        {alternative('region_mean','区域均值')}
        {alternative('region_median','区域中位数')}
        {alternative('eroded_mean','去边后均值 · '+s.radius+' 像素')}
        {s.method==='patch_mean'&&alternative('patch_mean','重新推荐块大小',{patch_size:undefined})}
        {alternative('stride','单像元 · 步长 '+s.step)}
        {alternative('region_cluster','每区域 '+s.n_clusters+' 簇')}
        {!waiting&&<button type="button" onClick={()=>change({export_npz:!s.export_npz})}>{s.export_npz?'取消加存 NPZ':'同时保存 NPZ'}</button>}
      </div>
      {capped&&<small>换成其他取谱方式会取消块采样上限。</small>}
      <details><summary>对话示例</summary><SamplingGuide exportNpz={s.export_npz}/></details>
    </details>
  </>;
}

function SamplingAdvice({card}:{card:Card}){
  const {spec:s,class_sources,estimated_rows}=card;
  const regression=s.target_kind==='regression';
  const scarce=!regression&&class_sources&&Object.values(class_sources).some(n=>n<2);
  return <div className="sampling-advice">
    {s.method==='region_mean'&&<span>每个区域取一条平均光谱，减少同一区域的重复采样。</span>}
    {estimated_rows!==undefined&&<strong>预计 {estimated_rows.toLocaleString('zh-CN')} 条光谱。</strong>}
    {s.method==='stride'&&<span>{estimated_rows===0?'当前步长没有取到像元，请减小步长。':
      '单像元数据量较大。给新图上色请用原图建训练方案。'}</span>}
    {!regression&&card.classes.length<2?<p>仅有一个类别，可以导出或查看分布。分类还需要另一类已标注数据。</p>:
      scarce&&<p>有的类别只来自一张图，建议补充独立原图后再做分类评价。</p>}
    <small>{card.images===1?'只有一张原图，无法按原图留出测试集。':'按原图分组。同一实物的多张图请放在同一组，避免训练和测试重复。'}</small>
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
  const change=(patch:Partial<Spec>)=>void act(changeSampling(card,patch));
  const canModel=regression||Object.keys(card.counts??{}).length>=2||(!card.counts&&card.classes.length>=2);
  const purpose=regression&&s.purpose==='classify'?'inspect':s.purpose??'inspect';
  const targets=regression&&!check?.length?measuredTargets(card,values):null;
  const unitChecks=check?.filter(key=>values[key]?.trim())??[];
  const cubes=s.cube_ids;
  const imageDraft=card.measurement_pending&&!regression&&!newChat&&!card.external&&canModel&&
    cubes&&cubes.length===card.images&&cubes.length<=1000;
  const trainingAction=table_id&&canModel&&(card.measurement_pending?
    imageDraft&&<button type="button" disabled={disabled||!canTrain}
      onClick={()=>void send({kind:'annotation_complete',cube_ids:cubes})}>用本批原图建方案</button>:
    <button className={purpose==='classify'?'draft-primary':undefined}
      disabled={disabled||!canTrain} onClick={()=>void send({kind:'csv_start_training',table_id})}>
      用此表新建训练方案{newChat?'（新对话）':''}</button>);
  const folderAction=sessionId&&(card.exports?.csv||card.exports?.npz)&&<button
    className={purpose==='export'?'draft-primary':undefined} onClick={()=>void showFolder()}>打开所在文件夹</button>;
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
  return <section className={'draft-review sampling-card'+(card.patch_preview?' sampling-blocks':'')} aria-label="光谱采样方案">
    <header><strong>光谱采样 · {running?'执行中':{review:card.missing?'待补充':'待确认',running:'执行中',succeeded:'已完成',failed:'失败'}[card.status]}</strong>
      <span>{card.external?'外部 ENVI + JSON':card.spec.cube_ids?'指定图片的已保存标注':'项目全部已保存标注'} · {card.images} {card.external?'对':'张'}{card.patch_preview?' · '+card.classes.length+' 类':''}</span>
      {!running&&<button type="button" onClick={onHide}
        title={card.status==='succeeded'&&table_id?'可在项目光谱表中查看和下载':'可从项目光谱表重新打开采样卡'}>隐藏</button>}</header>
    {(!card.patch_preview||card.status!=='review')&&<p>{s.purpose&&!regression&&purposeLabels[s.purpose]+' · '}{card.regions} 个有效区域 · {card.classes.map(name=>
      card.class_sources?.[name]?name+' '+card.class_sources[name]+' 张':name).join('、')}</p>}
    {card.status==='review'&&!running?<fieldset disabled={disabled}>
      {card.missing?<SamplingChoices card={card} change={change}/>:<>
        {card.patch_preview?<PatchPreview plan={card.patch_preview} sessionId={sessionId} token={review_token}
          total={card.regions} resize={size=>change({patch_size:size})}/>:<SamplingAdvice card={card}/>}
        {card.patch_preview?<small>{title(s)}{s.finite_spectrum?' · 过滤异常块':''} · {s.name} · {regression?'回归':'分类'}表与 CSV{s.export_npz?' + NPZ':''} · 采集批次未知</small>:<>
        <dl className="sampling-facts">
          <dt>取谱</dt><dd>{title(s)}
            {['patch_mean','region_cluster'].includes(s.method)&&' · 种子 '+s.seed}
            {['patch_mean','region_cluster','eroded_mean'].includes(s.method)&&s.finite_spectrum&&' · 跳过含异常值的光谱或块'}</dd>
          <dt>保存</dt><dd>{s.name} · {regression?'连续实测值回归':'分类'} · 项目光谱表 + CSV{s.export_npz?' + NPZ':''}</dd>
        </dl>
        <small>采集批次未知，按普通表保存。{s.export_npz?'CSV 和 NPZ 来自同一份数据。':''}无需重新导入。</small></>}
        <SamplingChoices card={card} change={change}/>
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
        {!card.missing&&<button className="draft-primary" disabled={regression&&!targets||card.estimated_rows===0} onClick={()=>void act({kind:'sampling_confirm',review_token,
          ordinary_without_complete_batches:true,...(targets?{regression_targets:targets,target_unit:unit.trim()||null}:{})})}>确认执行采样</button>}
        <button onClick={()=>void act({kind:'sampling_cancel',review_token})}>取消采样</button>
      </div>
    </fieldset>:<p>{card.spec.name} · {title(card.spec)}</p>}
    {running&&<SamplingProgress progress={card.progress}/>}
    {card.error&&<p role="alert">{card.error}</p>}
    {card.status==='succeeded'&&table_id&&card.shape&&<>
      <strong>{card.shape[0]} 条光谱 × {card.shape[1]} 波段</strong>
      <small title={table_id}> · 项目表编号 {table_id.slice(0,8)}</small>
      <p>光谱行数不代表独立实物数。{card.images===1?'只有一张原图，请另备独立测试数据。':'已保留原图来源，无需重新导入。'}</p>
      <p>{card.wavelengths?card.wavelengths.join('–')+' nm':'未声明物理波长'} · {regression?'连续目标回归'+(card.target_unit?' · '+card.target_unit:''):'分类 · '+Object.entries(card.counts??{}).map(([name,n])=>name+' '+n).join(' · ')}</p>
      {!!card.zero_removed&&<p>余弦聚类剔除 {card.zero_removed} 个零范数像元。</p>}
      {!!card.export_failed?.length&&<p role="alert">项目光谱表已保存，{card.export_failed.join('、')} 导出失败。请另存到可写目录，无需重新采样。</p>}
      <p>{purpose==='export'?'数据已保存在项目里。需要时可以另存一份。':
        card.measurement_pending&&canModel?'这张表的物理量和缩放还需核对，暂不能直接训练。'+
          (imageDraft?'也可用已标注原图另建方案。':'可先查看数据分布。'):
        purpose==='classify'&&canModel&&card.images>1?'下一步先核对分组，留出测试图片，再比较预处理效果。':
        regression?'下一步核对实测值分布和分组，再建回归方案。':
        canModel?'下一步看各类光谱的差异，检查异常样本。':'先看这一类的光谱分布，补充其他类别后再训练。'}</p>
      <div className="work-actions">
        {purpose==='export'&&folderAction}
        {purpose==='classify'&&trainingAction}
        <button className={purpose==='inspect'||purpose==='classify'&&!canModel?'draft-primary':undefined} disabled={disabled} onClick={()=>void send({kind:'data_profile_run',source_kind:'project_csv',table_id})}>查看数据分布</button>
        <details className="sampling-options"><summary>更多操作</summary>
          <div className="work-actions">
            {purpose!=='classify'&&trainingAction}
            {onViewer&&<button type="button" onClick={()=>onViewer({kind:'spectral_table',tableId:table_id,name:card.spec.name})}>查看提取数据</button>}
            {purpose!=='export'&&folderAction}
            <button disabled={saving} onClick={()=>void saveCopy()}>{saving?'正在另存…':'另存到其他目录'}</button>
          </div>
          {Object.values(card.exports??{}).map(path=><p className="sampling-path" key={path}>已保存至 <span>{path}</span></p>)}
        </details>
      </div>
    </>}
    {actError&&!running&&<p role="alert">{actError}</p>}
    {saved&&<p role="status">{saved}</p>}
    {error&&<p role="alert">{error}</p>}
  </section>;
}
