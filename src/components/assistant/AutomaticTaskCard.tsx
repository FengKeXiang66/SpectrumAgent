import type { TaskOperation } from './ui-actions';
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
  const [expanded,setExpanded] = useState<boolean>();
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
  const act = (operation:TaskOperation)=>void session.request({
    ui_action:{kind:'annotation_task',operation,control_ref:task.control_ref},
  });
  const running = active(task);
  const outcome = task.status==='completed' && task.failed>0
    ? (task.failed===task.total?'全部失败':'部分失败') : status[task.status];
  const canAct = session.canSend && !session.state.pending && !session.annotationLocked;
  const saved = task.review_saved ?? task.saved_images?.length ?? 0;
  const allSaved = task.status==='completed' && saved>0 && saved===task.total &&
    !task.failed && !task.empty && !task.pending && !task.canceled && !task.untouched &&
    !task.images?.length && !task.missing_images?.length && !Object.keys(task.errors).length;
  if (!running && !warning && !(expanded ?? !allSaved)) return <button type="button"
    aria-expanded={false} onClick={()=>setExpanded(true)}>
    {operation[task.operation]} · {allSaved ? `已全部保存 ${saved} 张` : outcome} · 展开
  </button>;
  return <section className="draft-review auto-job-card" aria-label="自动标注任务" onKeyDown={event=>event.stopPropagation()}>
    <div className="work-actions">
      <strong>{operation[task.operation]} · {task.scheme} · {outcome}</strong>
      {!running && !warning && <button type="button" aria-expanded onClick={()=>setExpanded(false)}>收起</button>}
    </div>
    <p>{task.description} · 已处理 {task.done}/{task.attempt} 张
      {running && task.status==='running' && ' · '+task.phase}</p>
    {running && <progress aria-label="本次处理进度" max={task.attempt} value={task.done} style={{width:'100%'}}/>}
    <p>{[task.ready && '生成 '+task.ready+' 张',saved && '已保存 '+saved+' 张',
      task.empty && '未检出 '+task.empty+' 张',
      task.failed && '失败 '+task.failed+' 张',task.protected && '已保护 '+task.protected+' 张',
      task.pending && '待处理 '+task.pending+' 张'].filter(Boolean).join(' · ')}</p>
    {!running && !warning && !!task.images?.length &&
      <button className="draft-primary" disabled={!canAct}
        onClick={()=>session.openChatScope({batch:task.job_ref,items:task.images!})}>核对并保存 · {task.images.length} 张</button>}
    {Object.keys(task.errors).length>0 && <p>异常摘要 · {Object.entries(task.errors).map(([key,count])=>key+' × '+count).join('，')}</p>}
    {!!warning && <p role="status">{warning}</p>}
    <fieldset disabled={!canAct}>
      <div className="work-actions">
        {warning && <button onClick={()=>act('progress')}>刷新任务</button>}
        {running && task.status!=='canceling' &&
          <button onClick={()=>act('stop')}>停止自动标注</button>}
        {!!task.failed && <button onClick={()=>act('errors')}>查看失败原因</button>}
        {!running && !warning && !!task.missing_images?.length && <button
          onClick={()=>session.openChatScope({items:task.missing_images!})}>手动补标未检出的 {task.missing_images.length} 张</button>}
        {!running && !warning && !!task.saved_images?.length &&
          <button className={task.images?.length?undefined:'draft-primary'}
            onClick={()=>session.openChatScope({items:task.saved_images!,saved:true})}>查看已保存标注 · {task.saved_images.length} 张</button>}
        {!running && !warning && !!task.ready && !task.images?.length && !task.missing_images?.length &&
          !task.saved_images?.length && <button onClick={()=>act('results')}>核对标注状态</button>}
        {!running && !warning && <>
          {!!task.failed && <button onClick={()=>act('retry_failed')}>重试失败项</button>}
          {!!task.untouched && <button onClick={()=>act('resume')}>继续未尝试</button>}
          {!!task.empty && <button onClick={()=>act('retry_empty')}>重试未检出</button>}
        </>}
      </div>
    </fieldset>
    {!running && !!task.ready && task.scheme!=='自动筛选单波段阈值' &&
      <details className="intake-more"><summary>更多操作</summary>
        <button disabled={!canAct}
          onClick={()=>act('verify_task')}>重新核验</button>
      </details>}
  </section>;
}
