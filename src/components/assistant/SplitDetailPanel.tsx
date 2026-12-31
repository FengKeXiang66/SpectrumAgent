import {useState} from 'react';

type Item={number:number;name:string;counts:Record<string,number>};
export type SplitDetail={train_total:number;test_total:number;train_items:Item[];test_items:Item[];truncated:boolean};
const roles={train:'训练集',test:'测试集'};
export function splitRows(items:Item[],query:string,expanded:boolean){
  const q=query.trim().toLowerCase();
  const matches=q?items.filter(row=>[row.number,row.name,...Object.keys(row.counts)].join(' ').toLowerCase().includes(q)):items;
  const folded=!expanded&&matches.length>30;
  return {matches,folded,rows:folded?[...matches.slice(0,20),...matches.slice(-5)]:matches};
}

export function splitGroups(detail:SplitDetail,side:string,query:string,open:Record<string,boolean>){
  return (['train','test'] as const).filter(role=>side==='all'||role===side).map(role=>({
    role,...splitRows(role==='train'?detail.train_items:detail.test_items,query,open[role])
  }));
}

export default function SplitDetailPanel({detail,independenceDetail}:{detail:SplitDetail;independenceDetail?:string}){
  const [side,setSide]=useState('all');
  const [query,setQuery]=useState('');
  const [open,setOpen]=useState<Record<string,boolean>>({});
  return <details className="draft-details split-detail">
    <summary>划分明细{independenceDetail?'与独立性':''}（训练 {detail.train_total} / 测试 {detail.test_total}）</summary>
    {independenceDetail&&<pre className="split-independence">{independenceDetail}</pre>}
    {detail.truncated&&<p>仅展示部分明细，汇总按全部数据计算</p>}
    <select aria-label="划分范围" value={side} onChange={e=>setSide(e.target.value)}>
      <option value="all">全部</option><option value="train">训练集</option><option value="test">测试集</option>
    </select>
    <input type="search" placeholder="搜索编号、名称或类别" value={query} onChange={e=>setQuery(e.target.value)}/>
    {splitGroups(detail,side,query,open).map(({role,matches,rows,folded})=>{
      return <section key={role}><strong>{roles[role]} · {matches.length} 项</strong>
        {matches.length>30&&<button type="button" onClick={()=>setOpen({...open,[role]:folded})}>{folded?'展开本侧全部':'收起'}</button>}
        {rows.map((item,i)=><div key={i}>{folded&&i===20&&<p>… 省略 {matches.length-25} 项 …</p>}
          #{item.number} · {item.name} · {Object.entries(item.counts).map(([k,n])=>k+' '+n).join('、')}</div>)}
      </section>;
    })}
  </details>;
}
