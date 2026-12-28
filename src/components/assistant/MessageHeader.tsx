import { useEffect, useRef, useState } from 'react';
import { displayTime, type Trace, type WorkItem } from './workTrace';
import './work-trace.css';

const defaults = {assistant:'SpectrumAgent', user:'我'};
type Speaker = keyof typeof defaults;
const preferenceKey = 'spectrumagent.chat.names.v1';
function clean(value:unknown) {
  return typeof value==='string' ? value.trim().slice(0,20) : '';
}
function readNames() {
  try {
    const value = JSON.parse(localStorage.getItem(preferenceKey) ?? '{}');
    return {user:clean(value.user)||defaults.user, assistant:clean(value.assistant)||defaults.assistant};
  } catch { return defaults; }
}

export function useSpeakers() {
  const [names,setNames] = useState(readNames);
  const [editing,edit] = useState<Speaker>();
  const dialog=useRef<HTMLDialogElement>(null);
  useEffect(()=>{ if (editing) dialog.current?.showModal(); },[editing]);
  const editor = editing && <dialog className="speaker-editor" aria-label="修改对话昵称" ref={dialog} onClose={()=>edit(undefined)}>
    <form onSubmit={event=>{
      event.preventDefault();
      const name = clean(new FormData(event.currentTarget).get('nickname'));
      const next = {...names,[editing]:name || defaults[editing]};
      setNames(next);
      try { localStorage.setItem(preferenceKey,JSON.stringify(next)); } catch { /* Session-only fallback. */ }
      dialog.current?.close();
    }}>
      <label>{editing==='user'?'我的昵称':'助手昵称'}
        <input name="nickname" autoFocus maxLength={20} defaultValue={names[editing]} placeholder={defaults[editing]}
          onFocus={event=>event.target.select()}/>
      </label>
      <small>仅在本机显示，留空恢复默认名称。</small>
      <footer><button type="button" onClick={()=>dialog.current?.close()}>取消</button><button type="submit">保存</button></footer>
    </form>
  </dialog>;
  return {names,edit,editor};
}
export type Speakers = Pick<ReturnType<typeof useSpeakers>, 'names'|'edit'>;

export function SpeakerName({speakers,user=false}:{speakers:Speakers;user?:boolean}) {
  const role = user?'user':'assistant';
  return <button type="button" className="speaker-name" data-role={role}
    title="点击修改昵称" aria-label={'修改'+(user?'我的':'助手')+'昵称，当前为'+speakers.names[role]}
    onClick={()=>speakers.edit(role)}>
    <span className="speaker-avatar" aria-hidden="true">{user?
      <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.8" strokeLinecap="round">
        <circle cx="12" cy="8" r="4"/><path d="M4.5 20c.7-4 3.5-6 7.5-6s6.8 2 7.5 6"/>
      </svg>:<img src="/spectrum.svg" alt=""/>}</span>
    <bdi>{speakers.names[role]}</bdi>
  </button>;
}

const paths:Record<WorkItem['kind'],string> = {
  model:'M10 3q0 8-8 9 8 1 8 9 1-8 8-9-7-1-8-9Z M19 2v6m-3-3h6',
  files:'M2 6a2 2 0 0 1 2-2h5l3 3h8a2 2 0 0 1 2 2v9a2 2 0 0 1-2 2H4a2 2 0 0 1-2-2ZM2 10h20',
  run:'M5 4h14q2 0 2 2v12q0 2-2 2H5q-2 0-2-2V6q0-2 2-2Zm2 5 3 3-3 3m6 0h4',
  review:'M8 3H3v5m13-5h5v5M3 16v5h5m8 0h5v-5M7 12l3 3 7-7',
  chart:'M3 3v17h18M7 15v-4m5 4V6m5 9V9'
};
export function WorkTrace({trace,live=false}:{trace?:Trace;live?:boolean}) {
  if (!trace) return null;
  const {items,elapsed}=trace;
  if (!items.length) return elapsed && elapsed>=1000 ? <small className="turn-duration">用时 {displayTime(elapsed)}</small>:null;
  const issues=items.filter(item=>item.attention).length;
  return <details className="work-trace" aria-label="执行日志" open={live}>
    <summary>
      <svg viewBox="0 0 16 16" width="14" height="14" fill="none" stroke="currentColor" strokeWidth="1.6"><path d="m5 3 5 5-5 5"/></svg>
      工作过程 · {items.length} 步
      {!!elapsed && <span>用时 {displayTime(elapsed)}</span>}
      {!!issues && <span className="work-issue">{issues} 项需注意</span>}
    </summary>
    <ol>{items.map(({kind,title,note,status,attention},index)=>
      <li key={index} data-kind={kind}>
        <svg viewBox="0 0 24 24" width="17" height="17" fill="none" stroke="currentColor" strokeWidth="1.6"
          strokeLinejoin="round" strokeLinecap="round" aria-hidden="true"><path d={paths[kind]}/></svg>
        <span>{title}{note && <span className="work-note"> · {note}</span>}</span>
        {status && <span className={attention?'work-issue':'work-status'}>{status}</span>}
      </li>
    )}</ol>
  </details>;
}
