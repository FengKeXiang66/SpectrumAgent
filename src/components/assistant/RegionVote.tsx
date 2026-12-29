import {useEffect,useRef,useState,type ReactNode} from 'react';
import {save} from '@tauri-apps/plugin-dialog';
import {agent,type InferenceResult} from './api';
import {requestError} from './sse';
import './region-vote.css';

type Region = {
  region_id:string;status:'winner'|'tie'|'empty';total:number;valid:number;coverage:number;
  winner:string|null;top_share:number|null;margin:number;margin_share:number|null;
  counts:Record<string,number>;shares:Record<string,number|null>;x:number;y:number;
};
export type Vote = {
  key:string;run_id:string;file_index:number;source:'annotation_regions'|'saved_geometry';annotation_version:string;
  sha256?:string;details?:Region[];previews?:{whole:string;valid:string;hit:string};note?:string;
};
export type VoteMode='whole'|'valid';
const percent=(v:number|null)=>v===null?'—':(100*v).toFixed(1)+'%';
const png=(data:string)=>'data:image/png;base64,'+data;
const modes={pixel:'逐像元染色',whole:'区域投票染色',valid:'仅有效像元区域染色'};
type Props={sessionId:string;result:InferenceResult;row:InferenceResult['files'][number];input:ReactNode;
  prediction:ReactNode;initial?:VoteMode;onAnnotate?:()=>void};

export default function RegionVote({sessionId,result,row,input,prediction,initial,onAnnotate}:Props){
  const [open,setOpen]=useState(!!initial);
  const [vote,setVote]=useState<Vote>();
  const [busy,setBusy]=useState(false);
  const [error,setError]=useState('');
  const [message,setMessage]=useState('');
  const [mode,setMode]=useState<keyof typeof modes>(initial??'whole');
  const [selected,select]=useState<number>();
  const [retry,refresh]=useState(0);
  const busyRef=useRef(false);
  const hit=useRef<HTMLImageElement>(null);
  const {run_id,model_id,classes,colors}=result;
  const id=row.file_index;
  const rows=vote?.details??[], current=selected==null?undefined:rows[selected];
  const ties=rows.flatMap((r,i)=>r.status==='tie'?[i]:[]);
  const empty=rows.filter(r=>r.status==='empty').length;
  const ready=!!(rows.length&&vote?.sha256&&vote.previews);
  const accept=(v:Vote,key?:string)=>{
    if(v.run_id!==run_id||v.file_index!==id||(key&&(key!==v.key||!v.sha256||!v.details?.length||!v.previews)))
      throw Error('区域回执与所选文件不符');
    setVote(v);
  };
  useEffect(()=>{
    if(!open)return;
    let active=true;
    setBusy(true);setError('');setVote(undefined);select(undefined);setMessage('');
    void agent.regionVote(sessionId,model_id,run_id,id)
      .then(v=>{if(active)accept(v);})
      .catch(e=>{if(active)setError(requestError(e));})
      .finally(()=>{if(active)setBusy(false);});
    return ()=>{active=false;};
  },[sessionId,model_id,run_id,id,open,retry]);
  async function perform(exporting:boolean){
    if(busyRef.current||!vote)return;
    busyRef.current=true;setBusy(true);setError('');setMessage('');
    try{
      if(exporting){
        const path=await save({title:'导出区域结果',defaultPath:'regions-'+run_id.slice(0,8)+'-'+(id+1)+'.zip',
          filters:[{name:'ZIP',extensions:['zip']}]});
        if(!path)return;
        const reply=await agent.exportVote(sessionId,model_id,run_id,id,vote.key,path);
        if(!reply.saved||!reply.bytes)throw Error('未收到导出回执');
        setMessage('已导出原分辨率 PNG、NPZ、统计 CSV 和来源摘要。');
      }else{
        accept(await agent.regionVote(sessionId,model_id,run_id,id,vote.key),vote.key);
        setMode(initial??'whole');
      }
    }catch(e){
      setError(requestError(e));
      if(!exporting)setVote(undefined);
    }finally{setBusy(false);busyRef.current=false;}
  }
  const title=(r:Region)=>r.winner!==null?classes[r.winner]:r.status==='tie'?'平票待判':'无有效票';
  const badge=(color:string,text:string)=><span className="inference-legend"><span style={{backgroundColor:color}}/>{text}</span>;
  return <section className="region-vote" aria-label="区域投票">
    {!open?<button disabled={!sessionId} onClick={()=>setOpen(true)}>按区域投票</button>:<>
      <div className="rv-controls">
        {vote&&<span>{vote.source==='annotation_regions'?'归档实例轮廓':'正式保存的轮廓'} · 版本 {vote.annotation_version.slice(0,8)}</span>}
        {vote&&!ready&&<button disabled={busy} onClick={()=>void perform(false)}>生成当前文件的区域投票</button>}
        {ready&&Object.entries(modes).map(([value,label])=><button key={value} aria-pressed={mode===value}
          onClick={()=>setMode(value as keyof typeof modes)}>{label}</button>)}
        {ready&&<button disabled={busy} onClick={()=>void perform(true)}>导出区域结果</button>}
        {busy&&<span role="status">正在核对本机归档…</span>}
      </div>
      {vote&&!ready&&<p>每个有效分类像元计一票，唯一最高票获胜，无需过半。平票和无有效票分别待判。仅使用当前文件。</p>}
      {error&&<div role="alert">{error} <button disabled={busy} onClick={()=>refresh(n=>n+1)}>重新查询</button>
        {onAnnotate&&<button onClick={onAnnotate}>打开标注</button>}</div>}
      {message&&<p role="status">{message}</p>}
    </>}
    {ready&&<div className="rv-summary">
      <strong>{rows.length} 区 · {rows.length-ties.length-empty} 已判</strong>
      {Object.keys(classes).map(k=>{
        const n=rows.filter(r=>r.winner===k).length;
        return <span key={k}>{badge(colors[k],classes[k]+' '+n+' · '+percent(n/rows.length))}</span>;
      })}
      {badge('#ffce42','平票 '+ties.length)}{badge('#97a3b8','无有效票 '+empty)}
      {badge('#0a1119',mode==='valid'?'轮廓外或无效':'轮廓外')}
      <button disabled={!ties.length} onClick={()=>{
        select(ties[(ties.indexOf(selected??-1)+1)%ties.length]);setMode('whole');
      }}>定位平票区域</button>
    </div>}
    <div className="inference-image-pair">{input}
      {!ready||mode==='pixel'?prediction:<figure><figcaption>{modes[mode]} · 点击轮廓查看票数</figcaption>
        <div className="rv-plot">
          <img ref={hit} hidden alt="" src={png(vote!.previews!.hit)}/>
          <img src={png(vote!.previews![mode])} alt={modes[mode]} onClick={event=>{
            const map=hit.current;
            if(!map?.naturalWidth)return;
            const rect=event.currentTarget.getBoundingClientRect();
            const x=Math.floor((event.clientX-rect.left)*map.naturalWidth/rect.width);
            const y=Math.floor((event.clientY-rect.top)*map.naturalHeight/rect.height);
            const canvas=document.createElement('canvas');
            const context=canvas.getContext('2d')!;
            context.drawImage(map,x,y,1,1,0,0,1,1);
            const [a,b,c]=context.getImageData(0,0,1,1).data;
            const i=a*65536+b*256+c;
            select(i?i-1:undefined);
          }}/>
          {current&&row.shape&&<i style={{left:(current.x+.5)*100/row.shape[1]+'%',top:(current.y+.5)*100/row.shape[0]+'%'}}/>}
        </div></figure>}
    </div>
    {ready&&<>
      <div className="rv-controls">
        <label>区域明细 <select value={selected??''} onChange={e=>select(e.target.value===''?undefined:Number(e.target.value))}>
          <option value="">选择区域</option>
          {rows.map((r,i)=><option key={r.region_id} value={i}>#{r.region_id} · {title(r)}</option>)}
        </select></label>
        {current&&<span>有效票 {current.valid} / {current.total} · 覆盖率 {percent(current.coverage)} · 最高票率 {percent(current.top_share)} · 票差 {current.margin}（{percent(current.margin_share)}）</span>}
      </div>
      {current&&<div className="rv-bars">{Object.keys(classes).map(k=><div key={k}>
        <span>{classes[k]}</span><div><i style={{width:percent(current.shares[k]??0),background:colors[k]}}/></div>
        <strong>{current.counts[k]} 票 · {percent(current.shares[k])}</strong>
      </div>)}</div>}
      <p>{vote?.note}</p>
    </>}
  </section>;
}
