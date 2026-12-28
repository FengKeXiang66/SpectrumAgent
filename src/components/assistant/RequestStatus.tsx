import {useEffect, useState, useSyncExternalStore} from 'react';
import type { AssistantSession } from './useSession';
import { SpeakerName, WorkTrace, type Speakers } from './MessageHeader';
import type { Trace } from './workTrace';

type Props = {session:AssistantSession; speakers?:Speakers; tail?:Trace};

function Elapsed({startedAt}:{startedAt?:string}) {
  const [now,setNow]=useState(Date.now);
  const start=Date.parse(startedAt??'');
  useEffect(()=>{
    if(!Number.isFinite(start))return;
    const timer=setInterval(()=>setNow(Date.now()),200);
    return ()=>clearInterval(timer);
  },[start]);
  if(!Number.isFinite(start))return null;
  return <span className="reply-elapsed">请求已用时 {(Math.max(0,now-start)/1000).toFixed(1)} 秒</span>;
}

function LiveReply({session,speakers,tail}:Props) {
  const {replyStream,state,stopping}=session;
  const text=useSyncExternalStore(replyStream.subscribe,replyStream.snapshot,replyStream.snapshot);
  return <div className="reply-live">
    {speakers&&<SpeakerName speakers={speakers}/>}
    <WorkTrace trace={tail} live/>
    <div className="reply-phase">
      <span role="status">{stopping?'正在停止，等待当前操作安全结束':text?'正在生成回复':state.phase??'正在核对请求状态'}</span>
      <Elapsed startedAt={session.requestStartedAt}/>
    </div>
    {text&&<div className="reply-preview" aria-label="生成中，内容尚未定稿">{text}</div>}
  </div>;
}

export default function RequestStatus({session,speakers,tail}:Props) {
  const {state,stopError,syncError,active}=session;
  const recoverable=!!session.recoveryId&&!state.preExecution&&!syncError&&
    (active?.request?.status==='interrupted'||active?.request?.status==='failed');
  // A terminal event may arrive before the data catalog refresh completes.
  // Do not start a second assistant bubble during that refresh.
  return <>
    {state.busy && !state.delivered ? <LiveReply session={session} speakers={speakers} tail={tail}/> :
      !!tail?.items.length && <div className="reply-live">{speakers&&<SpeakerName speakers={speakers}/>}<WorkTrace trace={tail}/></div>}
    {stopError&&<p role="alert" className="agent-error">{stopError}</p>}
    {syncError&&<p role="alert" className="agent-error">{syncError}</p>}
    {recoverable&&!state.busy&&<div className="agent-interrupted" role="status">
      <span>{session.recoveryNotice}</span>
      <button type="button" disabled={!session.canSend||!session.canEditOriginal} onClick={session.editLastRequest}>重新编辑请求</button>
      {!session.stopped&&<button type="button" disabled={!session.canSend} onClick={()=>void session.continueRequest()}>核对并继续未完成</button>}
    </div>}
    {((stopError&&active?.request?.status==='running')||(!state.busy&&(recoverable||stopError||syncError||state.error)))&&
      <button type="button" onClick={()=>void session.refreshSession().catch(()=>undefined)}>核对会话状态</button>}
  </>;
}
