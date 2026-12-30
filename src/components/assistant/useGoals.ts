import { useEffect, useRef, useState } from 'react';
import { agent } from './api';
import { requestError } from './sse';
import { belongs, instruction, type Instruction, type GoalState, type GoalTask, type Mode } from './goal-state';

export function useGoals(id:string|undefined, project:string|null|undefined, enabled:boolean,
                         busy:boolean, generation:number, requestId?:string) {
  const [snapshot,setSnapshot]=useState<GoalState|null>(null);
  const [error,setError]=useState('');
  const [sending,setSending]=useState(false);
  const [stopping,setStopping]=useState('');
  const [notice,setNotice]=useState('');
  const epoch=useRef(0);
  const post=useRef(false);
  const retry=useRef(new Map<string,Instruction>());
  const serial=useRef(0);
  const state=belongs(snapshot,id,project)?snapshot:null;
  const poll=busy || !!state?.paused || !!state?.tasks.length;
  useEffect(()=>{
    epoch.current++;
    post.current=false;
    setSending(false);setError('');setNotice('');setStopping('');setSnapshot(null);
    return ()=>{epoch.current++;};
  },[id,project,generation]);
  useEffect(()=>{
    if(!id||!project||!enabled)return;
    let disposed=false;
    let timer:ReturnType<typeof setTimeout>;
    async function read(session:string){
      const ticket=++serial.current;
      try {
        const next=await agent.instructions(session);
        if(!disposed && ticket===serial.current && belongs(next,id,project))setSnapshot(next);
      }catch{
        if(!disposed && ticket===serial.current)setError('插话状态读取失败，请核对会话。');
      }finally{
        if(!disposed && poll)timer=setTimeout(()=>void read(session),1200);
      }
    }
    void read(id);
    return ()=>{disposed=true;clearTimeout(timer);};
  },[enabled,id,project,poll,requestId,generation,busy]);

  async function submit(mode:Mode,text:string,references?:Instruction['references']) {
    if(!id||!state||post.current||!text.trim()||!enabled)return false;
    const key=JSON.stringify([project,id]);
    const prior=retry.current.get(key);
    const payload=instruction(state,mode,text,JSON.stringify(prior?.references)===JSON.stringify(references)?prior:undefined);
    if(references)payload.references=references;
    retry.current.set(key,payload);
    const ticket=epoch.current;
    post.current=true;setSending(true);setError('');serial.current++;
    try {
      const result=await agent.interrupt(id,payload);
      if(ticket!==epoch.current || !belongs(result,id,project))return false;
      serial.current++;
      retry.current.delete(key);
      setSnapshot(result);
      if(result.receipt==='conflict'){
        setError('目标版本已更新。请核对后重新发送。');
        return false;
      }
      return true;
    }catch(e){
      if(ticket===epoch.current)setError(requestError(e)+'。未自动重发，再次提交相同内容将核对原请求。');
      return false;
    }finally{
      if(ticket===epoch.current){post.current=false;setSending(false);}
    }
  }

  async function stop(target:GoalTask|string) {
    if(!id||!state||stopping||!enabled)return;
    const ticket=epoch.current;
    setStopping(typeof target==='string'?target:target.task_id);setNotice('');setError('');
    try {
      if(typeof target==='string'){
        await agent.cancelRequest(id,target);
        if(ticket===epoch.current)setNotice('已请求停止插话回复，后台计算不受影响。');
      }else{
        const result=target.flow==='experiment'?await agent.experimentTask(id,target.task_id,'cancel')
          :target.flow==='study'?await agent.study(id,target.task_id,'cancel')
          :await agent.cancelInference(id,target.model_id!,target.task_id);
        if(ticket===epoch.current)setNotice(result.cancel_requested?'已请求停止该计算，等待安全检查点。':'请核对任务最新状态。');
      }
    }catch(e){if(ticket===epoch.current)setError(requestError(e));}
    finally{if(ticket===epoch.current)setStopping('');}
  }
  return {state,error,notice,sending,submit,stopping,stop};
}
