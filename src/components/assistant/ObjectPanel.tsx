import {useEffect,useState,type RefObject} from 'react';
import {agent,type ObjectPage,type SessionObject} from './api';
import type {AssistantSession} from './useSession';
import {occurrences} from './object-refs';
import './objects.css';

export function useObjects(session:AssistantSession,active:boolean,search:string,offset=0,browse=false,group?:string,reload=0){
 const [data,set]=useState<{key:string;page?:ObjectPage;error?:boolean}>();
 const id=session.active?.id,project=session.projectId;
 const key=JSON.stringify([session.generation,session.selectionEpoch,id,project,search,offset,browse,group,reload]);
 useEffect(()=>{
   if(!active||!id||!project||session.active?.project_id!==project||session.activeSessionId!==id)return;
   let live=true;
   const timer=setTimeout(()=>void agent.objects(id,{project_id:project,search,offset,browse,group}).then(page=>{
     if(live&&page.session_id===id&&page.project_id===project)set({key,page});
   }).catch(()=>{if(live)set({key,error:true});}),115);
   return ()=>{live=false;clearTimeout(timer);};
 },[key,active,session.activeSessionId,session.active?.project_id,session.active?.history_watermark,session.state.busy]);
 return active&&data?.key===key?data:undefined;
}

const categories:Record<string,string>={model:'模型与结果',inference:'模型与结果',vote:'模型与结果',report:'模型与结果',
 group:'数据与标注',image:'数据与标注',annotation:'数据与标注',table:'数据与标注'};
const status:Record<string,string>={succeeded:'已完成',failed:'失败',running:'运行中',queued:'排队中',cancelled:'已取消',interrupted:'已中断'};
function RegionCounts({session,row}:{session:AssistantSession;row:SessionObject}){
 const [value,change]=useState(''),[offset,move]=useState(0);
 const [page,load]=useState<Awaited<ReturnType<typeof agent.objectCounts>>>(),[failed,fail]=useState(false);
 useEffect(()=>{
   let current=true;
   load(undefined);fail(false);
   const timer=setTimeout(()=>void agent.objectCounts(session.active!.id,{project_id:session.projectId!,vote:row.alias,offset,
     ...(value?{region:Number(value)}:{})}).then(result=>{if(current)load(result);}).catch(()=>{if(current)fail(true);}),200);
   return ()=>{current=false;clearTimeout(timer);};
 },[value,offset,row.version]);
 return <section aria-label="投票区域">
  <input aria-label="区域编号" placeholder="按区域编号查票数" inputMode="numeric" value={value}
    onChange={e=>{if(/^\d{0,15}$/.test(e.target.value)){change(e.target.value);move(0);}}}/>
  {failed?'归档不可用，请核对权限和版本。':!page?'核对中…':!page.total?'无匹配记录':
   <>{page.items.map(item=><p key={item.region}>区域 {item.region} · {Object.entries(item.counts).map(([k,n])=>'类别 '+k+' '+n+' 票').join('，')}</p>)}
    {offset>0&&<button onClick={()=>move(offset-12)}>上一页</button>}
    {offset+12<page.total&&<button onClick={()=>move(offset+12)}>下一页</button>}</>}
 </section>;
}
function Details({row,session}: {row:SessionObject;session:AssistantSession}){
 const [copy,note]=useState('复制编号');
 return <div className="obj-detail">{row.source} {row.time&&' · '+new Date(row.time).toLocaleString()}
   <div>后台编号</div><code>{row.id}</code>
   <button type="button" onClick={async()=>{try{await navigator.clipboard.writeText(row.id);note('已复制');}catch{note('请选中编号复制');}}}>{copy}</button>
   <div>绑定版本 <code>{row.version}</code></div>
   {row.fingerprint&&<div>归档指纹 <code>{row.fingerprint}</code></div>}
   {row.frozen?'冻结范围，仅核对元数据':row.kind==='vote'?'可按区域查询票数': ['model','group','image'].includes(row.kind)?
     '可引用建推理草稿，执行需另行核对确认':'只读引用，修改与执行请使用原业务卡片'}
   {row.kind==='vote'&&<RegionCounts session={session} row={row}/>}
 </div>;
}

export function CiteResult({session,input,kind,id,revision}:{session:AssistantSession;input:RefObject<HTMLTextAreaElement|null>;
  kind:string;id:string;revision?:number}){
 const [message,note]=useState('');
 async function cite(){
   const sid=session.active?.id,project=session.projectId;
   if(!sid||!project)return;
   note('正在核对…');
   try{
     const page=await agent.objects(sid,{project_id:project,search:id});
     if(!session.isCurrentEpoch(session.selectionEpoch)||page.session_id!==sid||page.project_id!==project)return;
     const matches=page.items.filter(row=>row.kind===kind&&row.id===id&&(revision===undefined||row.revision===revision));
     if(matches.length!==1){note('此版本不可引用，请重新核对。');return;}
     session.toggleObject(matches[0],input,undefined,true);note('');
   }catch{note('无法核对结果，请刷新目录。');}
 }
 return <span className="obj-chips"><button type="button" onClick={()=>void cite()}>引用此结果</button>
   {message&&<small role="status">{message}</small>}</span>;
}

export default function ObjectPanel({session,active,input,onEdit}:{session:AssistantSession;active:boolean;
 input:RefObject<HTMLTextAreaElement|null>;onEdit():void}){
 const [q,search]=useState(''),[mode,select]=useState('本对话'),[offset,page]=useState(0);
 const [detail,expand]=useState(''),[group,inside]=useState<string>(),[reload,refresh]=useState(0),[error,warn]=useState('');
 const browse=mode==='从项目选择',used=mode==='本次引用';
 const data=useObjects(session,active&&!used,q,offset,browse,group,reload);
 const selected=new Set(occurrences(session.content).map(m=>m.alias));
 const items=used?(session.draft?.objects??[]).filter(r=>selected.has(r.alias)&&(r.alias+r.name+r.id).includes(q)):data?.page?.items??[];
 const groups=new Map<string,SessionObject[]>();
 for(const row of items){
   const name=categories[row.kind]??'方案与中间产物';
   if(!groups.has(name))groups.set(name,[]);
   groups.get(name)!.push(row);
 }
 function reset(next:string,g?:string){select(next);inside(g);page(0);search('');expand('');warn('');}
 async function bring(row:SessionObject){
   try{
     const result=await agent.objects(session.active!.id,{project_id:session.projectId!,bring:row.version});
     if(!result.items.length||!session.isCurrentEpoch(session.selectionEpoch))return;
     reset('本对话');search(result.items[0].alias);refresh(n=>n+1);
   }catch{warn('引入失败，请核对项目和来源对话。');}
 }
 return <section className="obj-panel" aria-label="科研对象目录">
  <input type="search" maxLength={128} value={q} placeholder="搜索名称、引用或后台编号" aria-label="搜索对话对象"
    onChange={e=>{search(e.target.value);page(0);}}/>
  <div className="obj-filters">{['本对话','本次引用','从项目选择'].map(m=><button type="button" key={m}
    aria-pressed={mode===m} onClick={()=>reset(m)}>{m}{m==='本次引用'?' '+selected.size:''}</button>)}
    <button type="button" title="刷新目录" onClick={()=>refresh(n=>n+1)}>↻</button></div>
  {group&&<button type="button" onClick={()=>reset('本对话')}>← 返回 · @{group}</button>}
  {(error||data?.error)&&<p role="alert">{error||'读取失败，请刷新或核对会话。'}</p>}
  {!items.length&&!(used&&selected.size)&&!data?.error&&<p>{!session.active?'请先打开对话':!used&&!data?'正在读取…':'没有匹配的对象'}</p>}
  {used&&[...selected].filter(alias=>!session.draft.objects?.some(o=>o.alias===alias)&&alias.includes(q)).map(alias=>
   <p key={alias}>@{alias} · 正在核验手输编号，若无匹配请重新选择</p>)}
  {[...groups].map(([title,rows])=><details key={title} open>
   <summary>{title}<small>{rows.length}</small></summary>
   {rows.map(row=><div className="obj-item" key={row.version} data-chosen={selected.has(row.alias)}>
    <div className="obj-entry">
     <button type="button" aria-expanded={detail===row.version} onClick={()=>expand(detail===row.version?'':row.version)}>
      <strong>{row.name}</strong><small>{row.prefix} · {status[row.status]??row.status}{row.revision!=null?' · 修订 '+row.revision:''}</small>
     </button>
     {browse?<button type="button" className="obj-ref" onClick={()=>void bring(row)}>引入</button>:
      <button type="button" className="obj-ref" aria-pressed={selected.has(row.alias)} onClick={()=>{
       onEdit();session.toggleObject(row,input);
      }}>@{row.alias}</button>}
    </div>
    {detail===row.version&&<><Details row={row} session={session}/>{row.kind==='group'&&<button type="button" onClick={()=>reset('本对话',row.alias)}>展开逐张选择</button>}</>}
   </div>)}
  </details>)}
  {!!data?.page&&data.page.total>30&&<div className="obj-filters"><button disabled={!offset} onClick={()=>page(offset-30)}>上一页</button>
   {offset+1}–{offset+items.length} / {data.page.total}<button disabled={offset+30>=data.page.total} onClick={()=>page(offset+30)}>下一页</button></div>}
  <p>点击名称查看来源。点击 @ 编号仅引用到本条消息。</p>
 </section>;
}
