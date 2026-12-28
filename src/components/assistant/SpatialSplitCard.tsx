import {useEffect, useMemo, useRef, useState} from 'react';
import {datasets} from '../datasets/api.ts';
import {agent} from './api.ts';
import type {Scalars} from './sse.ts';
import type {SendAction} from './ui-actions.ts';

type View = Awaited<ReturnType<typeof agent.spatialPreview>>;
type Layer = View & {background:string; ids:Uint32Array; cols:number; rows:number};

async function loadLayer(sessionId:string, previewId:string, number:number):Promise<Layer> {
  const view = await agent.spatialPreview(sessionId,previewId,number);
  const mask = new Image();
  mask.src = 'data:image/png;base64,' + view.mask;
  const [background] = await Promise.all([
    datasets.preview(view.cube_id,{bands:'auto',stretch:'auto',size:'preview'}), mask.decode()
  ]);
  const canvas = document.createElement('canvas');
  canvas.width = mask.width;
  canvas.height = mask.height;
  const ctx = canvas.getContext('2d')!;
  ctx.drawImage(mask,0,0);
  const pixels = ctx.getImageData(0,0,mask.width,mask.height).data;
  const ids = new Uint32Array(mask.width*mask.height);
  for(let i=0;i<ids.length;i++) ids[i]=pixels[4*i]|pixels[4*i+1]<<8|pixels[4*i+2]<<16;
  return {...view, background:'data:image/png;base64,'+background.png_base64,ids,cols:mask.width,rows:mask.height};
}

export function classify(regions:number[][],axis:number,cut:number,before:boolean) {
  let tests=0, crossing=0;
  const colors = [0];
  for(const region of regions){
    const test = (region[axis]<cut)===before;
    const crosses = region[axis+2]<cut && cut<region[axis+4];
    if(test) tests++;
    if(crosses) crossing++;
    colors.push(crosses?3:test?2:1);
  }
  return {colors,tests,crossing};
}

const palette = [[0,0,0,0],[28,146,255,160],[255,108,20,180],[255,234,0,205]];

export default function SpatialSplitCard({sessionId,card,disabled,send}:{
  sessionId:string;card:Scalars;disabled:boolean;send:SendAction
}) {
  const preview_id=String(card.spatial_id);
  const settings=JSON.parse(String(card.spatial_json));
  const [number,setNumber]=useState(Number(card.image_number));
  const numbers=Array.isArray(card.image_numbers)?card.image_numbers as number[]:Array.from({length:Number(card.image_count)},(_,i)=>i+1);
  const page=numbers.indexOf(number);
  const [single,setSingle]=useState(Object.keys(settings.overrides).length>0);
  const [layer,setLayer]=useState<Layer>();
  const [error,setError]=useState(false);
  const [drag,setDrag]=useState<number>();
  const canvas=useRef<HTMLCanvasElement>(null);
  const original=settings.overrides[number]??settings.position;
  const position=drag??original;
  const axis=settings.axis==='horizontal'?1:0;
  const before=settings.test_side==='before';
  const noTest=card.no_test===true;
  const cut=layer?layer.low+position*(layer.high-layer.low):0;
  const {colors,tests,crossing}=useMemo(()=>classify(layer?.regions??[],axis,cut,before),[layer,axis,cut,before]);
  useEffect(()=>{
    let current=true;
    setError(false);
    setLayer(undefined);
    loadLayer(sessionId,preview_id,number).then(value=>{if(current)setLayer(value)})
      .catch(()=>{if(current)setError(true)});
    return ()=>{current=false};
  },[sessionId,preview_id,number]);
  useEffect(()=>{
    const ctx=canvas.current?.getContext('2d');
    if(!ctx||!layer)return;
    const frame=requestAnimationFrame(()=>{
      const image=ctx.createImageData(layer.cols,layer.rows);
      for(let i=0;i<layer.ids.length;i++) if(layer.ids[i]) image.data.set(palette[colors[layer.ids[i]]],4*i);
      ctx.putImageData(image,0,0);
    });
    return ()=>cancelAnimationFrame(frame);
  },[layer,colors]);

  function move(value:number) {
    setDrag(undefined);
    if(!disabled&&value!==original) void send({kind:'spatial_move',preview_id,position:value,...(single?{image_number:number}:{})});
  }
  function fraction(e:React.PointerEvent<HTMLDivElement>) {
    const box=e.currentTarget.getBoundingClientRect();
    const pixel=axis?(e.clientY-box.top)/box.height*layer!.height:(e.clientX-box.left)/box.width*layer!.width;
    return Math.max(.001,Math.min(.999,Math.round(1000*(pixel-layer!.low)/(layer!.high-layer!.low))/1000));
  }
  const percent=layer?100*cut/(axis?layer.height:layer.width)+'%':'';
  return <div className="agent-bubble spatial-split">
    <strong>图内空间划分 · 预览</strong>
    <div><button disabled={page<=0} onClick={()=>setNumber(numbers[page-1])}>上一张</button>
      图片 #{number} · {page+1} / {numbers.length}
      <button disabled={page>=numbers.length-1} onClick={()=>setNumber(numbers[page+1])}>下一张</button>
    </div>
    <p>{settings.basis==='image'?'整幅图':'标注范围'} · 距{axis?'上':'左'}边 {+(position*100).toFixed(1)}% · {axis?(before?'上':'下'):(before?'左':'右')}{noTest?'侧留出（不设测试集）':'侧测试'}</p>
    {error?<p>预览不可用，请核对训练方案后重新请求划分。</p>:!layer?<p>正在载入当前图…</p>:<>
      <div className="spatial-image" style={{width:Math.min(460,380*layer.width/layer.height),aspectRatio:layer.width+'/'+layer.height}}
        onPointerDown={e=>{if(!disabled&&e.button===0){e.currentTarget.setPointerCapture(e.pointerId);setDrag(fraction(e))}}}
        onPointerMove={e=>{if(e.currentTarget.hasPointerCapture(e.pointerId))setDrag(fraction(e))}}
        onPointerCancel={()=>setDrag(undefined)}
        onPointerUp={e=>{if(e.currentTarget.hasPointerCapture(e.pointerId))move(fraction(e))}}>
        <img src={layer.background} alt="当前原图伪彩预览" draggable={false}/>
        <canvas ref={canvas} width={layer.cols} height={layer.rows}/>
        <span style={axis?{top:percent,width:'100%',height:2,left:0}:{left:percent,height:'100%',width:2,top:0}}/>
      </div>
      <p>本图 · 🔵 训练 {layer.regions.length-tests}　🟠 {noTest?'留出':'测试'} {tests}　🟡 跨线 {crossing}（已按重心计入）</p>
      <div><select disabled={disabled} value={single?'one':'all'} onChange={e=>setSingle(e.target.value==='one')}>
        <option value="all">拖动调整全部图片（重置单图位置）</option><option value="one">仅调整本图</option>
      </select></div>
    </>}
    <p>全部 · 训练 {card.training_regions} / {noTest?'留出':'测试'} {card.test_regions} 个区域 · {noTest?'仅训练定型（留出区不参与测试，可供推理）':'同图探索性评价'}</p>
    {card.invalid_images&&<p>第 {card.invalid_images} 张有一侧为空，请调整。</p>}
    <button className="draft-primary" disabled={disabled||!layer||!!card.invalid_images||drag!==undefined}
      onClick={()=>void send({kind:'spatial_apply',preview_id})}>应用划分到训练方案</button>
  </div>;
}
