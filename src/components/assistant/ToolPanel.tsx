import {useEffect,useRef,useState} from 'react';
import {preprocessing} from '../preprocess/api';
import type {AssistantSession} from './useSession';
import {fillIntent,contextOf,filters,sections,
  type Catalog,type Destination,type Entry,type Filter} from './sidebar-catalog';
import {configurable} from './tool-parameters';
import {ToolDetail} from './ToolDetail';
import {guideUndo,type GuideFill} from './workflow-guide';

function useSavedIds(name:string){
  const key='spectrumagent.sidebar.v1.'+name;
  const [ids,setIds]=useState<string[]>(()=>{
    try{
      const saved=JSON.parse(localStorage.getItem(key)??'[]');
      return Array.isArray(saved)?saved.filter(id=>typeof id==='string'):[];
    }catch{return [];}
  });
  function save(next:string[]){
    setIds(next);
    try{localStorage.setItem(key,JSON.stringify(next));}catch{/* usable in memory */}
  }
  return [ids,save] as const;
}
type Props={onVote?:import('./InferenceResultsView').OpenInferenceView;session:AssistantSession;active:boolean;lookup?:{query:string};
  onOpen(target:Destination):void;onFill(prompt:string):void};
export default function ToolPanel({session,onVote,active,lookup,onOpen,onFill}:Props){
  const [catalog,setCatalog]=useState<Catalog>();
  const [failed,fail]=useState(false);
  const [attempt,retry]=useState(0);
  useEffect(()=>{
    if(!active||catalog)return;
    let live=true;
    fail(false);
    void preprocessing.sidebarCatalog().then(data=>{
      if(!live)return;
      if(data.version!==1||data.authority!=='advisory_only'||!Array.isArray(data.items)||!Array.isArray(data.groups))
        throw Error('catalog');
      setCatalog(data);
    }).catch(()=>{if(live)fail(true);});
    return ()=>{live=false;};
  },[active,catalog,attempt]);
  if(!catalog||!catalog.items.length)return <div hidden={!active} className="work-panel">
    <p role="status">{failed?'本机目录暂不可用，请检查引擎后重试。':catalog?'本机目录暂无公开条目。':'正在读取本机目录…'}</p>
    {(failed||catalog)&&<button type="button" onClick={()=>{setCatalog(undefined);retry(n=>n+1);}}>重新读取</button>}
  </div>;
  return <ToolBrowser {...{session,onVote,active,lookup,onOpen,onFill,catalog}}/>;
}

const hints:Record<Filter,string>={
  '全部':'按任务查阅，执行条件请看详情。',
  '收藏':'收藏仅保存在本机。',
  '当前可用':'当前可打开对应页面或核对卡，不代表可执行。',
  'AI 可用':'按工具策略筛选，不代表本轮已开放。',
  '本机直达':'可直达关联页面，不启动计算。',
};
export function ToolBrowser({catalog,onVote,session,active,lookup,onOpen,onFill}:Props&{catalog:Catalog}){
  const [stars,saveStars]=useSavedIds('favorites');
  const [recent,saveRecent]=useSavedIds('recent');
  const [query,search]=useState('');
  const [filter,selectFilter]=useState<Filter>('全部');
  const [configure,setConfigure]=useState(false);
  const [pick,select]=useState<Entry>();
  const [last,setLast]=useState<GuideFill|null>(null);
  const [expanded,expand]=useState<Record<string,boolean>>({});
  const list=useRef<HTMLDivElement>(null);
  const back=useRef<HTMLButtonElement>(null);
  const trigger=useRef<HTMLButtonElement|null>(null);
  const ctx=contextOf(session);
  useEffect(()=>{
    if(!lookup)return;
    select(undefined);search(lookup.query);selectFilter('全部');
    if(list.current)list.current.scrollTop=0;
  },[lookup]);
  useEffect(()=>{if(pick)back.current?.focus({preventScroll:true});},[pick]);
  useEffect(()=>{if(last&&session.content!==last.prompt)setLast(null);},[session.content,last]);
  const undo=guideUndo(session.content,last);
  function remember(id:string){saveRecent([id,...recent.filter(v=>v!==id)].slice(0,5));}
  function fill(line:string){
    if(!pick)return;
    const result=fillIntent(session,line,onFill);
    if(!result)return;
    setLast(result);
    remember(pick.id);
  }
  function star(item:Entry){
    const saved=stars.includes(item.id);
    return <button type="button" className="tool-star" aria-pressed={saved} aria-label={(saved?'取消收藏':'收藏')+item.title}
      onClick={()=>saveStars(saved?stars.filter(id=>id!==item.id):[...stars,item.id])}>{saved?'★':'☆'}</button>;
  }
  function goBack(){
    select(undefined);
    requestAnimationFrame(()=>trigger.current?.focus({preventScroll:true}));
  }
  const groups=sections(catalog,ctx,query,filter,stars,recent);
  const count=[...groups.values()].reduce((total,items)=>total+items.length,0);
  // Folded shortcuts must not hide the original rows from their categories.
  if(!query.trim()&&filter==='全部'){
    const hidden=['当前推荐','最近使用'].flatMap(name=>expanded[filter+name]?[]:groups.get(name)??[]);
    const visible=new Set([...groups].filter(([name])=>catalog.groups.includes(name)).flatMap(([,rows])=>rows).concat(hidden));
    for(const group of catalog.groups){
      const rows=catalog.items.filter(item=>item.group===group&&visible.has(item));
      if(rows.length)groups.set(group,rows);
    }
  }
  return <section className="tool-panel" aria-label="算子与工具目录" hidden={!active}
    onKeyDown={event=>{if(event.key==='Escape'&&pick&&!(event.target instanceof HTMLSelectElement))goBack();}}>
    {undo!==undefined&&<div className="guide-fill-note" role="status">已填入，尚未发送
      <button type="button" disabled={ctx.blocked} onClick={()=>{
        if(!session.isCurrentEpoch(session.selectionEpoch))return;
        onFill(undo);setLast(null);
      }}>撤销</button></div>}
    <div className="tool-head" hidden={!!pick}>
      <input type="search" placeholder="搜索名称、缩写或登记名" aria-label="搜索算子与工具" value={query}
        onChange={e=>{search(e.target.value);if(list.current)list.current.scrollTop=0;}}/>
      <div className="tool-filters">{filters.map(f=><button key={f} type="button" aria-pressed={filter===f}
        onClick={()=>{selectFilter(f);if(list.current)list.current.scrollTop=0;}}>{f}</button>)}</div>
      <small role="status">{count} 项 · {hints[filter]}</small>
    </div>
    <div className="tool-scroll" ref={list} hidden={!!pick}>
      {!count&&<p>没有匹配项。请清空搜索或切换筛选。</p>}
      {[...groups].map(([group,rows])=>{
        const key=(query.trim()?'search:'+query:filter)+group;
        const open=expanded[key]??(!!query.trim()||filter!=='全部'||group==='光谱预处理');
        return <section key={group}>
          <button className="tool-group" type="button" aria-expanded={open} onClick={()=>expand({...expanded,[key]:!open})}>
            <span>{open?'▾':'▸'} {group}</span><small>{rows.length}</small></button>
          {open&&rows.map(item=>{
            const edit=configurable(item);
            const openItem=(button:HTMLButtonElement,config=false)=>{
              trigger.current=button;setConfigure(config);select(item);
            };
            return <div className="tool-row" key={item.id}>
              {star(item)}
              <button type="button" className="tool-name" title={item.title} onClick={e=>openItem(e.currentTarget)}>
                <strong>{item.title}</strong>
              </button>
              <button type="button" className="tool-shortcut" onClick={e=>openItem(e.currentTarget,edit)}>
                {edit?'配置':'查看'}
              </button>
            </div>;
          })}
        </section>;
      })}
    </div>
    {pick&&<>
      <div className="tool-return"><button type="button" ref={back} onClick={goBack}>‹ 返回目录</button>{star(pick)}</div>
      <div className="tool-scroll"><ToolDetail onVote={onVote} configure={configure} catalog={catalog} item={pick} ctx={ctx} session={session} onFill={fill}
        onOpen={dest=>{remember(pick.id);onOpen(dest);}}/></div>
    </>}
  </section>;
}
