import type {SessionObject} from './api';
export type MessagePin=Pick<SessionObject,'alias'|'id'|'kind'|'version'> & {position:number};
export const mentionEnd=/(?:^|[^A-Za-z0-9._%+-])@([^@\s，。！？、]*)$/u;
export function occurrences(text:string){
  return Array.from(text.matchAll(/(?<![A-Za-z0-9._%+-])@(模型|推理|投票|报告|训练方案|推理方案|训练|寻优|候选|影像组|影像|标注|光谱表|快照|预处理|处理|体检|方案)[0-9]+/gu),
    m=>({alias:m[0].slice(1),start:m.index,end:m.index+m[0].length}));
}
export function pinsFor(text:string,objects:SessionObject[]=[]):MessagePin[]|undefined{
  const pins:MessagePin[]=[];
  for(const {alias,start} of occurrences(text)){
    const row=objects.find(r=>r.alias===alias);
    if(!row)return;
    pins.push({alias,kind:row.kind,id:row.id,version:row.version,position:Array.from(text.slice(0,start)).length});
  }
  return pins.length?pins:undefined;
}
// Never drop picked versions when the same message also contains typed aliases.
export async function resolveMentions(text:string,existing:SessionObject[],lookup:(alias:string)=>Promise<SessionObject[]>){
  const aliases=[...new Set(occurrences(text).map(m=>m.alias))];
  if(aliases.length>32)throw new Error('引用过多');
  return Promise.all(aliases.map(async alias=>{
    const pinned=existing.find(r=>r.alias===alias);
    if(pinned)return pinned;
    const matches=(await lookup(alias)).filter(r=>r.alias===alias);
    if(matches.length!==1)throw new Error('引用已失效');
    return matches[0];
  }));
}
export function insertObject(text:string,row:SessionObject,start:number,end:number){
  const left=text.slice(0,start),right=text.slice(end);
  const token=occurrences(left+right).some(m=>m.alias===row.alias)?'':
    (/[A-Za-z0-9._%+-]$/.test(left)?' ':'')+'@'+row.alias+' ';
  return {text:left+token+right,caret:left.length+token.length};
}
export function withoutObject(text:string,alias:string){
  for(const m of occurrences(text).reverse())if(m.alias===alias)text=text.slice(0,m.start)+text.slice(m.end);
  return text;
}
