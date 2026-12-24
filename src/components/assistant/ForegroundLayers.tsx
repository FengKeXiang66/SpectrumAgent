import { useEffect, useState } from 'react';
import { agent } from './api';
import type { AssistantSession } from './useSession';
import type { Scalars } from './sse';

const legends:Record<string,string> = {
  input:'原图通道合成 · 仅显示拉伸',
  mask:'绿色为可送入分类器的中心',
  reasons:'黄色为低亮度，粉色为侧边，紫色为质量或邻域，蓝色为图像边界',
  difference:'绿色为新增，红色为移除，其他位置不变',
};
const title = (key:string) => key==='current'?'当前':key;

export default function ForegroundLayers({session,summary}:{session:AssistantSession;summary:Scalars}) {
  const sid=session.active?.id;
  const busy=session.state.busy || session.active?.request?.status==='running';
  const {foreground_group:group, plan, reference, layer, image_numbers:numbers}=summary;
  const key=JSON.stringify([sid,session.active?.history_watermark,group,numbers,plan,reference,layer]);
  const [images,setImages]=useState<{key:string; rows?:{number:number;src:string;size:string}[]}>();
  useEffect(()=>{
    setImages(undefined);
    if (!sid || busy || typeof group!=='string' || typeof plan!=='string' || typeof reference!=='string'
        || typeof layer!=='string' || !legends[layer] || typeof numbers!=='string') return;
    let live=true, timer:number|undefined;
    async function load(id:string,group:string,plan:string,reference:string,layer:string,numbers:string) {
      let until=Infinity;
      const rows=[];
      for (const number of numbers.split(',').map(Number)) {
        if(!live) return;
        const result=await agent.foregroundLayer(id,group,number,plan,reference,layer);
        until=Math.min(until,Date.now()+result.expires_in*1000);
        rows.push({number,src:'data:image/png;base64,'+result.png_base64,size:result.width+' × '+result.height});
      }
      if(!live) return;
      if(until<=Date.now()) { setImages({key}); return; }
      setImages({key,rows});
      timer=window.setTimeout(()=>setImages({key}),until-Date.now());
    }
    void load(sid,group,plan,reference,layer,numbers).catch(()=>{if(live) setImages({key});});
    return ()=>{live=false;window.clearTimeout(timer);};
  },[sid,busy,group,plan,reference,layer,numbers,key]);
  if(busy || typeof layer!=='string' || typeof plan!=='string' || typeof reference!=='string') return null;
  if(images?.key!==key) return <p role="status">正在复核前景图层来源…</p>;
  if(!images.rows) return <p role="status">图层已失效或无法核验，请回到原推理草稿重新比较。</p>;
  return <section aria-label="推理前景试算图层">
    {images.rows.map(row=><figure key={row.number} style={{margin:'0.5rem 0'}}>
      <figcaption>第 {row.number} 张 · {title(plan)}
        {layer==='difference'?' 相对 '+title(reference):''} · 原图 {row.size}</figcaption>
      <img style={{display:'block',maxWidth:'100%',maxHeight:480,objectFit:'contain'}}
        src={row.src} alt={'第 '+row.number+' 张 · '+legends[layer]}/>
    </figure>)}
    <small>{legends[layer]}。缩略图仅供定位，计数使用完整原图。</small>
  </section>;
}
