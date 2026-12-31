import {ExploreButton} from '../exploration/Exploration';
import {useEffect,useLayoutEffect,useRef,useState} from 'react';
import {open} from '@tauri-apps/plugin-dialog';
import {invoke} from '@tauri-apps/api/core';
import {join} from '@tauri-apps/api/path';
import type {AssistantSession} from './useSession';
import type {Preset,SendAction} from './ui-actions';
import {extractions} from './extraction-api';
import {spectralTables} from './spectral-table-api';
import {requestError} from './sse';
import {type SamplingChoice,type SamplingPurpose} from './SamplingGoals';
import SamplingPreprocess from './SamplingPreprocess';

import PatchPreview,{type PatchPlan} from './PatchPreview';

const methods={stride:'单像元',patch_mean:'完整块均值',region_mean:'区域均值',region_median:'区域中位数',eroded_mean:'腐蚀后均值',region_cluster:'区域聚类'};
type Spec={
  purpose?:SamplingPurpose|null;
  export_npz?:boolean;
  target_kind?:'classification'|'regression';
  method:keyof typeof methods;name:string;step:number;patch_size:number|null;seed:number;
  max_per_class:number|null;max_per_region:number|null;finite_spectrum:boolean;
  radius:number;minimum_retained_pixels:number;n_clusters:number;
  metric:'cosine'|'euclidean';representative:'mean'|'median';
  cube_ids?:string[]|null;image_refs?:string[]|null;annotation_refs?:string[]|null;
};
const stages={verify:'核验输入',extract:'提取光谱',publish:'保存与复核',export:'导出文件'};
type Progress={stage:keyof typeof stages;label:string;completed?:number;total?:number;unit?:string};
type Card={selection_scope?:'batch'|'project'|'selected'|'external';preset?:Preset;preset_revision?:number;progress?:Progress;status:'review'|'running'|'succeeded'|'failed';review_token:string;spec:Spec;
  intake_origin?:{id:string;count:number};measurement_pending?:boolean;patch_preview?:PatchPlan;estimated_rows?:number;class_sources?:Record<string,number>;supplied?:string[];
  missing?:string;question?:string;exports?:{csv?:string;npz?:string};export_failed?:string[];
  target_rows?:{key:string;source_id:string;name:string;region:string;measurement_ref?:string}[];target_unit?:string|null;
  images:number;regions:number;classes:string[];external:boolean;error?:string;table_id?:string;
  shape?:number[];wavelengths?:number[];counts?:Record<string,number>;zero_removed?:number;
  quality_check?:{sources:number|null;nonfinite:number;flat:number}};
type SamplingAction={kind:'sampling_open';all_saved?:boolean}
  |({kind:'sampling_start';purpose:SamplingPurpose;images:number;sampling_stamp?:string}&SamplingChoice&({intake_id:string}|{cube_ids:string[]}))
  |{kind:'sampling_preset';review_token:string;table_id:string;preset:Preset;revision:number}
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
  const presetReceipt=[...session.state.entries].reverse().find(row=>row.event==='step'&&row.data.status==='ok'&&
    row.data.tool==='experiments.sampling_presentation');
  const presetRevision=presetReceipt?.event==='step'&&presetReceipt.data.result_summary.preset?Number(presetReceipt.data.result_summary.revision):0;
  const hasAnchor=(!!id&&samplingStorage(id,'anchor')!==null)||session.state.entries.some(row=>row.event==='step'&&row.data.status==='ok'&&
    row.data.tool==='experiments.sampling_presentation'&&(!!row.data.result_summary.method||!!row.data.result_summary.preset));
  useEffect(()=>{
    const presetChanged=status==='succeeded'&&presetRevision>(card?.preset_revision??0);
    if(!id||!session.enabled||(!confirming&&(busy||acting.current||!presetChanged&&!shouldReadSampling(status,card?.status,hasAnchor))))return;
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
        const changed=!!card&&next.status==='succeeded'&&!!next.preset&&next.preset_revision===presetRevision&&
          card?.preset_revision!==next.preset_revision;
        if(changed)samplingStorage(id,'hidden',null);
        const hidden=samplingStorage(id,'hidden');
        if(hidden && hidden!==next.review_token)samplingStorage(id,'hidden',null);
        setCurrent(previous=>({
          id,card:next,
          restored:next.status==='succeeded'&&!changed&&!previous&&status==='succeeded',
          hidden:!changed&&next.status!=='running'&&!next.progress && (hidden===next.review_token ||
            (previous?.id===id && previous.card.review_token===next.review_token && previous.hidden)),
          buttonAfter:next.preset_revision===presetRevision?undefined:anchor(id,next),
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
  },[epoch,id,session.active,session.enabled,busy,confirming,card?.status,hasAnchor,presetRevision]);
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

export function changeSampling(card:Card, patch:Partial<Spec>):SamplingAction {
  const spec={...card.spec,...patch};
  // JSON omits undefined. Send an explicit reset to distinguish it from a partial edit.
  const recommend='patch_size' in patch&&patch.patch_size===undefined&&spec.method==='patch_mean';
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
    spec:{...Object.fromEntries(Object.entries(spec).filter(([key])=>key!=='current_batch'&&chosen.has(key))),
      ...(recommend?{patch_size:null}:{})}};
}

function SamplingChoices({card,change}:{card:Card;change:(patch:Partial<Spec>)=>void}){
  const s=card.spec;
  if(card.missing==='patch_size'||card.missing==='n_clusters'){
    const patch=card.missing==='patch_size';
    return <><p role="status">{card.question}</p>
      <div className="work-actions">{(patch?[3,5,7]:[2,3,5]).map(n=>
        <button type="button" key={n} onClick={()=>change(patch?{patch_size:n}:{n_clusters:n})}>
          {patch?n+' × '+n:n+' 簇'}</button>)}</div></>;
  }
  const capped=!!(s.max_per_class||s.max_per_region);
  const waiting=card.missing==='method';
  const alternative=(method:Spec['method'],label:string,options:Partial<Spec>={})=>
    <button type="button" onClick={()=>change({method,...options})}>{label}</button>;
  return <>
    {waiting&&<>
      <p>{capped?'已设置分块上限，先看看能取多少条光谱。':'每个区域取一条平均光谱，还是分成小块分别取平均？'}</p>
      <div className="work-actions">
        {!capped&&alternative('region_mean','按区域采样')}
        {alternative('patch_mean','分块采样',{patch_size:card.supplied?.includes('patch_size')?s.patch_size:undefined})}
      </div>
    </>}
    <details className="sampling-options">
      <summary>其他采样方式与导出</summary>
      <div className="work-actions">
        {alternative('region_median','区域中位数')}
        {alternative('eroded_mean','去边后取平均')}
        {alternative('stride','单像元')}
        {alternative('region_cluster','区域聚类',{n_clusters:s.n_clusters})}
        {s.method!=='region_mean'&&s.method!=='patch_mean'&&!waiting&&alternative('region_mean','按区域采样')}
        {!waiting&&<button type="button" onClick={()=>change({export_npz:!s.export_npz})}>{s.export_npz?'取消加存 NPZ':'同时保存 NPZ'}</button>}
      </div>
      {waiting&&<small>{s.export_npz?'将保存 CSV 和 NPZ。':'选择采样方式后可加存 NPZ。'}</small>}
      {!waiting&&<small>{title(s)}
        {['patch_mean','region_cluster'].includes(s.method)&&' · 随机种子 '+s.seed}
        {s.finite_spectrum&&' · 过滤异常值'} · {s.name} · {s.target_kind==='regression'?'回归':'分类'}</small>}
      <small>{card.classes.map(name=>card.class_sources?.[name]?name+' '+card.class_sources[name]+' 张':name).join(' · ')}</small>
      {capped&&<small>切换采样方式会取消分块上限。</small>}
      {!waiting&&s.target_kind!=='regression'&&card.classes.length>1&&card.class_sources&&
        Object.values(card.class_sources).some(n=>n<2)&&<small>有的类别只来自一张图，建议补充独立原图再评价分类效果。</small>}
      <small>划分训练集和测试集时，同一实物的光谱请放在同一组。</small>
    </details>
  </>;
}

function SamplingAdvice({card}:{card:Card}){
  const {spec:s,estimated_rows}=card;
  return <p className="sampling-advice">
    {s.method==='region_mean'?'每个标注区域取一条平均光谱。':title(s)+'。'}
    {estimated_rows!==undefined&&<strong>预计 {estimated_rows.toLocaleString('zh-CN')} 条光谱。</strong>}
    {s.method==='stride'&&estimated_rows===0&&'请减小步长。'}
  </p>;
}

function SamplingProgress({progress}:{progress?:Progress}){
  const {label='正在核对采样请求',completed,total,unit}=progress??{};
  const measured=completed!==undefined&&total!==undefined&&total>0;
  return <div className="sampling-progress">
    <div role="status">{label}
      {measured&&<strong>{completed} / {total} {unit}</strong>}</div>
    <progress aria-label={label} max={measured?total:undefined} value={measured?completed:undefined}/>
  </div>;
}

export default function SamplingCard({card,confirming,sessionId,canTrain=true,canUseImages=canTrain,newChat,owner='',disabled,act,send,onHide,actError,onViewer}:{
  confirming?:boolean;sessionId?:string;canTrain?:boolean;canUseImages?:boolean;newChat?:boolean;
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
  const audit=card.quality_check;
  const analyze=purpose!=='export'&&canModel&&canTrain&&!card.preset&&!!table_id&&card.images>1;
  const targets=regression&&!check?.length?measuredTargets(card,values):null;
  const unitChecks=check?.filter(key=>values[key]?.trim())??[];
  const cubes=s.cube_ids;
  const imageDraft=canUseImages&&card.measurement_pending&&!regression&&!newChat&&!card.external&&canModel&&
    cubes&&cubes.length===card.images&&cubes.length<=1000;
  const preprocessing=purpose!=='export'&&table_id&&card.status==='succeeded'&&
      <SamplingPreprocess key={table_id+String(card.preset_revision??0)} sessionId={sessionId} tableId={table_id} token={review_token}
        preset={card.preset} choose={preset=>void act({kind:'sampling_preset',review_token,
          table_id,preset,revision:card.preset_revision??0})} images={imageDraft?cubes:undefined} canTrain={canTrain} disabled={disabled}
        pending={card.measurement_pending} newChat={newChat} canModel={canModel} send={send}/>;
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
    <header>
      <strong>{running?'正在采样':card.status==='succeeded'?'采样完成':card.status==='failed'?'采样失败':
        card.missing?'选择采样方式':s.method==='patch_mean'?'分块采样预览':'采样预览'}</strong>
      {card.status==='succeeded'&&<span>{s.method==='patch_mean'?s.patch_size+'×'+s.patch_size+' 分块均值':methods[s.method]}</span>}
      {card.status==='review'&&<span>{card.external?'外部 ENVI + JSON · ':card.selection_scope==='batch'?'建卡时本批 · ':card.selection_scope==='project'||!s.cube_ids?'全项目 · ':''}
        {card.images} {card.external?'对':'张图'} · {card.regions} 个区域</span>}
      {!running&&<button type="button" className="sampling-link" onClick={onHide}
        title="可从项目光谱表重新打开">收起</button>}
    </header>
    {card.status==='review'&&!running&&<fieldset disabled={disabled}>
      {card.missing?<SamplingChoices card={card} change={change}/>:<>
        {card.patch_preview?<PatchPreview plan={card.patch_preview} sessionId={sessionId} token={review_token}
          total={card.regions} resize={size=>change({patch_size:size})}/>:<SamplingAdvice card={card}/>}
        <SamplingChoices card={card} change={change}/>
        {regression&&<>
          <p>回归采样，请为每个区域填写一个实测值。</p>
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
      {!card.missing&&<small>采集批次未知，保存为普通项目光谱表和 CSV{s.export_npz?'、NPZ':''}。</small>}
      <div className="work-actions">
        {!card.missing&&<button className="draft-primary" data-chat-step="sample" disabled={regression&&!targets||card.estimated_rows===0} onClick={()=>void act({kind:'sampling_confirm',review_token,
          ordinary_without_complete_batches:true,...(targets?{regression_targets:targets,target_unit:unit.trim()||null}:{})})}>确认采样</button>}
        {!card.missing&&(s.method==='patch_mean'?
          <button type="button" onClick={()=>change({method:'region_mean'})}>改按区域采样</button>:
          <button type="button" onClick={()=>change({method:'patch_mean',patch_size:undefined})}>改为分块采样</button>)}
        <button onClick={()=>void act({kind:'sampling_cancel',review_token})}>取消采样</button>
      </div>
    </fieldset>}
    {running&&<SamplingProgress progress={card.progress}/>}
    {card.error&&<p role="alert">{card.error}</p>}
    {card.status==='succeeded'&&table_id&&card.shape&&<>
      <p>{card.images} 张图共提取 <strong>{card.shape[0].toLocaleString('zh-CN')} 条光谱</strong>，每条 {card.shape[1]} 个波段。已保存到项目。</p>
      {!!card.export_failed?.length&&<p role="alert">{card.export_failed.join('、')} 导出失败。请在采样详情中另存，无需重新采样。</p>}
      {audit&&<p className="sample-check" role="status">
        <strong>基础体检</strong> · {audit.sources!=null&&audit.sources+' 个来源 · '}
        {audit.nonfinite||audit.flat?
          `${audit.nonfinite} 条含无效数值，${audit.flat} 条光谱没有变化。请先核对原图和标注。`:
          '未发现无效数值或恒定光谱。'}
      </p>}
      <ExploreButton key={table_id} tableId={table_id} tableName={s.name}/>
      {analyze?<><p>回复“划分数据集”，预览分组。确认后只用训练集生成 A 数据分析报告。</p>
        <div className="work-actions">
          <button type="button" className="draft-primary" disabled={disabled}
            data-chat-step="split" data-chat-id={table_id} onClick={()=>void send({kind:'csv_start_training',table_id,preset:'raw'})}>
            划分数据{newChat?'（新对话）':''}</button>
        </div>
        <details className="sampling-options"><summary>选择预处理</summary>{preprocessing}</details>
      </>:preprocessing}
      {purpose==='export'&&folderAction}
      <details className="sampling-options">
        <summary>采样详情与导出</summary>
        <p>{s.name} · {title(s)} · {card.wavelengths?card.wavelengths.join('–')+' nm':'波长未知'}</p>
        <p>{regression?'回归'+(card.target_unit?' · '+card.target_unit:''):Object.entries(card.counts??{}).map(([name,n])=>name+' '+n+' 条').join(' · ')}</p>
        <small>光谱条数不等于独立样品数。{card.images===1?'只有一张原图，请另备独立测试数据。':'同一实物的光谱请放在同一组。'}</small>
        {!!card.zero_removed&&<p>已剔除 {card.zero_removed} 个零范数像元。</p>}
        <div className="work-actions">
          {onViewer&&<button type="button" onClick={()=>onViewer({kind:'spectral_table',tableId:table_id,name:card.spec.name})}>查看光谱表</button>}
          <button disabled={disabled} onClick={()=>void send({kind:'data_profile_run',source_kind:'project_csv',table_id})}>查看数据分布（整表）</button>
          {purpose!=='export'&&folderAction}
          <button disabled={saving} onClick={()=>void saveCopy()}>{saving?'正在另存…':'另存文件'}</button>
        </div>
        <small>查看整表会把全部来源记为开发数据。如需独立测试，请先划分。</small>
        {Object.values(card.exports??{}).map(path=><p className="sampling-path" key={path}><span>{path}</span></p>)}
      </details>
    </>}
    {actError&&!running&&<p role="alert">{actError}</p>}
    {saved&&<p role="status">{saved}</p>}
    {error&&<p role="alert">{error}</p>}
  </section>;
}
