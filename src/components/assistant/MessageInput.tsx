import { useLayoutEffect,useState,useRef,type RefObject } from 'react';
import type { AssistantSession } from './useSession';
import {useObjects} from './ObjectPanel';
import {mentionEnd,occurrences,withoutObject} from './object-refs';
import {filterSlashCommands,matchSlashQuery,type SlashCommand} from './slash-commands';

export default function MessageInput({ id, session, inputRef, attached, placeholder, onSlashCommand }: {
  attached?:boolean; id: string; session: AssistantSession; inputRef?: RefObject<HTMLTextAreaElement | null>; placeholder?: string;
  onSlashCommand?: (command: SlashCommand) => void;
}) {
  const { enabled, state, content, editComposer,draft,disarm } = session;
  const local=useRef<HTMLTextAreaElement>(null),fieldRef=inputRef??local;
  const [range,set]=useState<{start:number;end:number;draft:typeof draft;text:string}>(),[cursor,point]=useState(0);
  const [slashDismissed,setSlashDismissed]=useState(false);
  const [slashCursor,setSlashCursor]=useState(0);
  const menu=range&&range.draft===draft&&range.text===content?range:undefined;
  const slashQuery=!menu&&onSlashCommand&&enabled&&!state.pending?matchSlashQuery(content):null;
  const slashItems=slashQuery!==null&&!slashDismissed?filterSlashCommands(slashQuery):[];
  const slashOpen=slashItems.length>0;
  const activeSlash=Math.min(slashCursor,Math.max(0,slashItems.length-1));
  const data=useObjects(session,!!menu,menu?content.slice(menu.start+1,menu.end):'');
  const items=data?.page?.items??[];
  const aliases=[...new Set(occurrences(content).map(m=>m.alias))];
  useLayoutEffect(()=>{
    const field=fieldRef.current;
    if(field&&draft?.selection)field.setSelectionRange(...draft.selection);
    return disarm;
  },[fieldRef,draft,disarm]);
  function remember(field:HTMLTextAreaElement){
    if(field.value===draft.text)draft.selection=[field.selectionStart,field.selectionEnd,field.selectionDirection];
  }
  function suggest(field:HTMLTextAreaElement){
    const end=field.selectionStart,text=field.value,m=mentionEnd.exec(text.slice(0,end));
    point(0);set(m&&m[1].length<=128&&session.active&&!/^[FC]\d*$/i.test(m[1])?
      {start:end-m[1].length-1,end,draft,text}:undefined);
  }
  function pick(i:number){
    if(!menu||!items[i]||!session.isCurrentEpoch(session.selectionEpoch))return;
    session.toggleObject(items[i],fieldRef,[menu.start,menu.end]);set(undefined);
  }
  function pickSlash(i:number){
    const cmd=slashItems[i];
    if(!cmd||!onSlashCommand)return;
    setSlashDismissed(true);
    setSlashCursor(0);
    onSlashCommand(cmd);
  }
  return <div className="obj-editor">
    {slashOpen&&<div className="obj-menu slash-menu" role="listbox" id={id+'-slash'} aria-label="快捷指令">
      {slashItems.map((cmd,i)=><button type="button" role="option" id={id+'-slash-'+i} key={cmd.id}
        aria-selected={activeSlash===i} onMouseDown={e=>e.preventDefault()} onMouseEnter={()=>setSlashCursor(i)}
        onClick={()=>pickSlash(i)}>
        <span className="slash-name">/{cmd.name}</span>
        <span className="slash-desc">{cmd.description}</span>
      </button>)}
    </div>}
    {menu&&<div className="obj-menu" role="listbox" id={id+'-objects'} aria-label="对话对象">
      {!items.length&&(data?.error?'读取失败，请重试':data?'没有匹配对象，按 Esc 关闭':'正在读取…')}
      {items.map((row,i)=><button type="button" role="option" id={id+'-opt-'+i} key={row.version}
        aria-selected={cursor===i} onMouseDown={e=>e.preventDefault()} onClick={()=>pick(i)}>
        @{row.alias}　{row.name}　· {row.prefix}{row.revision!=null?' · 修订 '+row.revision:''}</button>)}
    </div>}
    {!!aliases.length&&<div className="obj-chips">本次引用{aliases.map(alias=><button type="button" key={alias}
      aria-label={'移除引用 '+alias} onClick={()=>{session.setContent(withoutObject(content,alias));fieldRef.current?.focus();}}>
      @{alias} ×</button>)}</div>}
    <textarea id={id} ref={fieldRef} rows={2} wrap="soft" disabled={!enabled}
      aria-autocomplete="list" aria-controls={slashOpen?id+'-slash':menu?id+'-objects':undefined}
      aria-activedescendant={slashOpen?id+'-slash-'+activeSlash:menu&&items[cursor]?id+'-opt-'+cursor:undefined}
      value={content} onSelect={event=>{remember(event.currentTarget);if(menu&&event.currentTarget.selectionStart!==menu.end)set(undefined);}}
      onBlur={event=>{remember(event.currentTarget);set(undefined);setSlashDismissed(true);}}
      onCompositionStart={()=>set(undefined)} onCompositionEnd={e=>suggest(e.currentTarget)}
      onChange={event=>{editComposer(event.target.value);remember(event.currentTarget);setSlashDismissed(false);setSlashCursor(0);
        if(!(event.nativeEvent as InputEvent).isComposing)suggest(event.currentTarget);}}
      placeholder={state.pending ? '可输入批准／拒绝，或直接自由提问' : (placeholder ?? '输入需要编排的任务')+' · / 快捷指令 · @ 引用对象'}
      onKeyDown={event => {
        if (event.nativeEvent.isComposing || event.nativeEvent.keyCode === 229)return;
        if(slashOpen&&['Escape','ArrowDown','ArrowUp','Enter','Tab'].includes(event.key)&&!event.shiftKey){
          event.preventDefault();event.stopPropagation();
          if(event.key==='Escape')setSlashDismissed(true);
          else if(event.key==='Enter'||event.key==='Tab'){if(!event.repeat)pickSlash(activeSlash);}
          else{
            const next=(activeSlash+(event.key==='ArrowDown'?1:-1)+slashItems.length)%slashItems.length;
            setSlashCursor(next);document.getElementById(id+'-slash-'+next)?.scrollIntoView({block:'nearest'});
          }
          return;
        }
        if(menu&&['Escape','ArrowDown','ArrowUp','Enter'].includes(event.key)&&!event.shiftKey){
          event.preventDefault();event.stopPropagation();
          if(event.key==='Escape')set(undefined);
          else if(event.key==='Enter'){
            const typed=content.slice(menu.start,menu.end);
            if(cursor===0&&occurrences(typed).some(m=>m.end===typed.length)&&'@'+items[0]?.alias!==typed){
              set(undefined); // An exact typed alias must never become a longer prefix match.
            }else if(!event.repeat)pick(cursor);
          }
          else if(items.length){
            const next=(cursor+(event.key==='ArrowDown'?1:-1)+items.length)%items.length;
            point(next);document.getElementById(id+'-opt-'+next)?.scrollIntoView({block:'nearest'});
          }
          return;
        }
        if (event.key !== 'Enter' || event.shiftKey) return;
        event.preventDefault();
        if (!event.repeat && session.canSend && !state.busy && (content.trim() || attached)) event.currentTarget.form?.requestSubmit();
      }} />
  </div>;
}
