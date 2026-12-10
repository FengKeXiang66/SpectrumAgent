import {useEffect,useId,useRef,useState,type CSSProperties,type KeyboardEvent,type PointerEvent} from 'react';

const MIN_WIDTH=240;
const DEFAULT_WIDTH=246;
const CHAT_WIDTH=320;
const preferenceKey='spectrumagent.assistant.sidebar-width';

export function useSidebarResize(collapsed:boolean){
 const rootRef=useRef<HTMLElement>(null);
 const sidebarId=useId();
 const [preferredWidth,setPreferredWidth]=useState(()=>{
  try{
   const saved=Number(localStorage.getItem(preferenceKey));
   return Number.isFinite(saved)&&saved>=MIN_WIDTH?saved:DEFAULT_WIDTH;
  }catch{return DEFAULT_WIDTH;}
 });
 const [maxWidth,setMaxWidth]=useState(Math.max(MIN_WIDTH,preferredWidth));
 const [resizing,setResizing]=useState(false);
 const drag=useRef<{pointerId:number;x:number;width:number}|null>(null);
 const width=Math.min(preferredWidth,maxWidth);
 const clamp=(value:number)=>Math.min(maxWidth,Math.max(MIN_WIDTH,value));

 useEffect(()=>{
  const root=rootRef.current;
  if(!root)return;
  const left=root.querySelector<HTMLElement>('.assistant-s01-left');
  const measure=()=>{
   const style=getComputedStyle(root);
   const gap=parseFloat(style.columnGap)||0;
   const padding=(parseFloat(style.paddingLeft)||0)+(parseFloat(style.paddingRight)||0);
   setMaxWidth(Math.max(MIN_WIDTH,Math.floor(root.clientWidth-padding-(left?.getBoundingClientRect().width??0)-2*gap-CHAT_WIDTH)));
  };
  measure();
  const observer=new ResizeObserver(measure);
  observer.observe(root);
  if(left)observer.observe(left);
  return ()=>observer.disconnect();
 },[]);

 useEffect(()=>{
  if(resizing)return;
  try{localStorage.setItem(preferenceKey,String(preferredWidth));}catch{/* Optional layout preference. */}
 },[preferredWidth,resizing]);

 useEffect(()=>{
  if(collapsed){drag.current=null;setResizing(false);}
 },[collapsed]);

 function onPointerDown(event:PointerEvent<HTMLDivElement>){
  if(event.button!==0)return;
  event.preventDefault();
  event.currentTarget.focus();
  event.currentTarget.setPointerCapture(event.pointerId);
  drag.current={pointerId:event.pointerId,x:event.clientX,width};
  setResizing(true);
 }
 function onPointerMove(event:PointerEvent<HTMLDivElement>){
  const start=drag.current;
  if(start?.pointerId===event.pointerId)setPreferredWidth(clamp(start.width+start.x-event.clientX));
 }
 function finish(){drag.current=null;setResizing(false);}
 function onKeyDown(event:KeyboardEvent<HTMLDivElement>){
  const next=event.key==='ArrowLeft'?width+10:event.key==='ArrowRight'?width-10:
   event.key==='Home'?MIN_WIDTH:event.key==='End'?maxWidth:null;
  if(next===null)return;
  event.preventDefault();
  setPreferredWidth(clamp(next));
 }
 return {rootRef,sidebarId,resizing,style:{'--assistant-sidebar-width':`${width}px`} as CSSProperties,
  separatorProps:{role:'separator' as const,tabIndex:0,'aria-label':'调整右侧栏宽度',
   'aria-orientation':'vertical' as const,'aria-controls':sidebarId,
   'aria-valuemin':MIN_WIDTH,'aria-valuemax':maxWidth,'aria-valuenow':width,
   title:'左右拖动调整侧栏宽度，方向键可微调',onPointerDown,onPointerMove,
   onPointerUp:finish,onPointerCancel:finish,onLostPointerCapture:finish,onKeyDown}};
}
