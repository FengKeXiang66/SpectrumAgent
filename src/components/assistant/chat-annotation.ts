export type ChatImage = {id:string; name:string; ref?:string};
export type ChatScope = { items:ChatImage[]; batch?:string; start?:number; saved?:boolean };
export type EditMode = 'move'|'brush'|'polygon'|'erase'|'remove';
export const tools: Record<EditMode,string> = {
  move:'查看', brush:'手绘补标', polygon:'多边形', erase:'橡皮', remove:'删除区域',
};
export type CanvasCommand =
  | {action:EditMode|'prev'|'next'|'close'|'cancel'|'undo'|'original'|'overlay'|'single'|'batch'|'check'|'focus'}
  | {action:'goto';image_number:number}
  | {action:'radius';radius:number}
  | {action:'label';label:string};
export type CanvasReceipt=CanvasCommand|{action:'open';intake_id?:string;targets?:string[]};
export type CanvasControl={
  binding:object;
  canDiscuss:boolean;
  confirm:(text:string)=>boolean;
  run:(command:CanvasCommand)=>void;
};

const confirmations={
  class:'确认改类',review:'确认本图轮廓',add:'确认补标',remove:'确认删除',cut:'确认删除',undo:'确认撤销',
};
export function confirmsCanvas(text:string,kind?:keyof typeof confirmations){
  return !!kind&&text.trim()===confirmations[kind];
}

// Never interpret chat text, historical events or a tool's arguments as a canvas instruction.
export function canvasReceipt(events:readonly import('./sse').AgentEvent[]):CanvasReceipt|undefined {
  const last=events.at(-1);
  if(last?.event!=='done'||!last.data.canvas_command)return;
  const command=last.data.canvas_command;
  const kind=command.action==='open'?'manual':'canvas';
  if(!events.some(e=>e.event==='step'&&e.data.status==='ok'&&e.data.tool==='annotation.guide'
    &&e.data.result_summary.kind===kind))return;
  return command;
}
