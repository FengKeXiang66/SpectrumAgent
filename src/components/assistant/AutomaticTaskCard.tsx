import { useEffect, useState } from 'react';
import type { AutomaticProgress } from './api';
import type { AssistantSession } from './useSession';

const status = {queued:'等待执行',running:'正在处理',canceling:'已请求停止',completed:'处理结束',
  canceled:'已停止',failed:'任务失败',interrupted:'服务中断'};
const operation = {start:'自动标注',verify:'重新核验',resegment:'重新分割',retry:'重试'};
const active = (p:AutomaticProgress)=>['queued','running','canceling'].includes(p.status);

export default function AutomaticTaskCard({id,initial,session}:{
  id:string; initial:AutomaticProgress; session:AssistantSession;
}) {
  const [task,setTask] = useState(initial);
  const [warning,setWarning] = useState('');
  const {readAutomatic,enabled} = session;
  useEffect(()=>{
    let disposed = false;
    let timer:ReturnType<typeof setTimeout>;
    let delay = 1500;
    setTask(initial);
    setWarning('');
    const refresh = async ()=>{
      try {
        const {automatic_task:next} = await readAutomatic(id);
        if (disposed) return;
        if (!next || next.job_ref!==initial.job_ref || next.control_ref!==initial.control_ref) {
          setWarning('当前任务已变化，请重新查看当前任务。');
          return;
        }
        setTask(next);
        setWarning('');
        if (!active(next)) return;
        delay = 1500;
      } catch {
        if (disposed) return;
        setWarning('进度刷新暂时失败，正在重连。');
        delay = Math.min(delay*2,30000);
      }
      timer = setTimeout(refresh,delay);
    };
    if (enabled && active(initial)) timer = setTimeout(refresh,delay);
    return ()=>{disposed=true;clearTimeout(timer);};
  },[id,initial,readAutomatic,enabled]);
  const send = (content:string)=>void session.request({content},{preserveComposer:true});
  const running = active(task);
  const outcome = task.status==='completed' && task.failed>0
    ? (task.failed===task.total?'全部失败':'部分失败') : status[task.status];
  const requestPreview = (command:string)=>send(command+' #'+task.control_ref);
  return <section className="draft-review" aria-label="自动标注任务" onKeyDown={event=>event.stopPropagation()}>
    <strong>{operation[task.operation]} · {task.scheme} · {outcome}</strong>
    <p>{task.description} · 原批次 {task.total} 张 · 本次完成 {task.done}/{task.attempt} 张
      {running && task.status==='running' && ' · '+task.phase}</p>
    <progress aria-label="本次处理进度" max={task.attempt} value={task.done} style={{width:'100%'}}/>
    <p>准备就绪 {task.ready} · 未检出 {task.empty} · 失败 {task.failed} · 待处理或未尝试 {task.pending}
      {' · '}保护或跳过 {task.protected} · 本次保留 {task.total-task.attempt}</p>
    {!!task.ready && <p>新候选需在工作台人工核查并保存。</p>}
    {Object.keys(task.errors).length>0 && <p>异常摘要 · {Object.entries(task.errors).map(([key,count])=>key+' × '+count).join('，')}</p>}
    {!!warning && <p role="status">{warning}</p>}
    <fieldset disabled={!session.canSend || !!session.state.pending}>
      <div className="work-actions">
        {warning && <button onClick={()=>send('查看当前任务')}>刷新任务</button>}
        {running && task.status!=='canceling' &&
          <button onClick={()=>send('停止当前自动标注 #'+task.control_ref)}>停止任务</button>}
        {!!task.failed && <button onClick={()=>send('查看失败原因')}>查看失败原因</button>}
        <button onClick={()=>send('查看本次自动标注结果')}>查看结果</button>
        {!running && !warning && <>
          {!!task.failed && <button onClick={()=>requestPreview('重试失败项')}>重试失败项</button>}
          {!!task.untouched && <button onClick={()=>requestPreview('继续未尝试图片')}>继续未尝试</button>}
          {!!task.empty && <button onClick={()=>requestPreview('重新处理未检出图片')}>重试未检出</button>}
          {!!task.ready && <button onClick={()=>requestPreview('重新核验本次自动标注结果')}>重新核验</button>}
        </>}
      </div>
    </fieldset>
    {session.openAnnotationOverview && <button disabled={!enabled || session.state.busy}
      onClick={session.openAnnotationOverview}>打开标注总览</button>}
  </section>;
}
