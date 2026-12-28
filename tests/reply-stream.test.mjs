import assert from 'node:assert/strict';
import test from 'node:test';
import { createReplyStream, parseSse, initialChat, reduceChat, isPreview } from '../src/components/assistant/sse.ts';

const delta=(seq,text)=>({event:'reply_delta',data:{seq,text}});
const state=(seq,state)=>({event:'round_state',data:{seq,state}});
const wire=({event,data})=>'event: '+event+'\ndata: '+JSON.stringify(data)+'\n\n';

test('strict ephemeral and activity frames',()=>{
  const events=[delta(1,' \n'),delta(2,'🟢'.repeat(200)),state(2,'answer'),state(3,'process'),
    ...['compatibility','center_replay'].map(activity=>({event:'progress',data:{phase:'tool',activity}}))];
  assert.deepEqual(parseSse(events.map(wire).join('')),events);
  for(const invalid of [delta(-1,'a'),delta(1.2,'a'),delta(1,''),delta(2,'字'.repeat(201)),state(1,'other'),
    {event:'round_state',data:{seq:1,state:'answer',unknown:null}},
    {event:'progress',data:{phase:'tool',activity:'other'}},{event:'progress',data:{phase:'tool',extra:1}}])
    assert.throws(()=>parseSse(wire(invalid)));
});

test('one preview per round, no side effects, stale frame, partial or provisional entries',t=>{
  let id=0, renders=0;
  const frames=new Map();
  globalThis.requestAnimationFrame=fn=>{frames.set(++id,fn);return id;};
  globalThis.cancelAnimationFrame=id=>frames.delete(id);
  t.after(()=>{delete globalThis.requestAnimationFrame;delete globalThis.cancelAnimationFrame;});
  function paint(){for(const fn of frames.values())fn();frames.clear();}
  const live=createReplyStream();
  live.subscribe(()=>renders++);
  live.reset('a');
  const text=' 保留\n，';
  const batch=Array.from({length:20},()=>delta(1,text));
  for(const part of batch)live.receive('a',part);
  assert.equal(frames.size,1);
  paint();
  assert.equal(renders,1);
  assert.equal(live.snapshot(),text.repeat(20));
  live.receive('a',state(1,'process'));
  assert.equal(live.snapshot(),'');
  live.receive('a',delta(2,'预览'));
  live.receive('a',delta(1,'旧轮'));
  paint();
  live.receive('a',state(2,'answer'));
  assert.equal(live.snapshot(),'预览');
  live.finish('a');
  assert.equal(live.snapshot(),'');
  const done={event:'done',data:{content:'定稿',step_count:0}};
  const chat=reduceChat(initialChat,{type:'events',events:[...batch,state(2,'answer'),done]});
  assert.deepEqual(chat.entries,[done]);
  assert.deepEqual([...batch,state(2,'answer'),done].filter(e=>!isPreview(e)),[done]);
  assert.deepEqual(reduceChat(chat,{type:'hydrate',entries:[done],pending:null}).entries,[done]);
  live.reset('b');
  live.receive('b',delta(1,'排队'));
  live.reset('c');
  live.receive('b',delta(1,'旧会话'));
  live.receive('c',delta(1,'安全部分'));
  paint();
  live.receive('c',delta(1,'未显示'));
  live.discard();
  const partial=live.finish('c');
  paint();
  assert.equal(partial,'安全部分');
  assert.equal(live.snapshot(),'');
  for(const code of ['REQUEST_STOPPED','REQUEST_INTERRUPTED','EGRESS_BLOCKED','LLM_TRANSPORT']){
    const error={event:'error',data:{code,detail:'失败'}};
    const stopped=reduceChat(initialChat,{type:'events',requestId:'c',events:[error],stoppedText:partial});
    const hydrate={type:'hydrate',entries:[{...error,requestId:'c'}],pending:null};
    const auto=reduceChat(stopped,{...hydrate,automatic:true});
    assert.equal(auto.entries[0].stoppedText,code==='REQUEST_STOPPED'?partial:undefined);
    assert.equal(reduceChat(auto,hydrate).entries[0].stoppedText,undefined);
  }
  const clarify={event:'clarify',data:{question:'选择哪组？'}};
  assert.deepEqual(reduceChat(initialChat,{type:'events',events:[clarify]}).entries,[clarify]);
});
