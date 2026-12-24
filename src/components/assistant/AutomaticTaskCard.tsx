import AutoChatResults from './AutoChatResults';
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
  const [saved,setSaved]=useState(0);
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
  },{preserveComposer:true});
  const running = active(task);
  const entries=session.state.entries;
  const last=entries.reduce((n,e,i)=>e.event==='user'?i:n,0);
  const requested=entries.slice(last).some(e=>e.event==='step' && e.data.result_summary.review_images===true &&
    e.data.result_summary.receipt_ref===task.job_ref);
  const outcome = task.status==='completed' && task.failed>0
    ? (task.failed===task.total?'全部失败':'部分失败') : status[task.status];
  return <section className="draft-review" aria-label="自动标注任务" onKeyDown={event=>event.stopPropagation()}>
    <strong>{operation[task.operation]} · {task.scheme} · {outcome}</strong>
    <p>{task.description} · 已处理 {task.done}/{task.attempt} 张
      {running && task.status==='running' && ' · '+task.phase}</p>
    {running && <progress aria-label="本次处理进度" max={task.attempt} value={task.done} style={{width:'100%'}}/>}
    <p>{[task.ready && '生成 '+task.ready+' 张',task.empty && '未检出 '+task.empty+' 张',
      task.failed && '失败 '+task.failed+' 张',task.protected && '已保护 '+task.protected+' 张',
      task.pending && '待处理 '+task.pending+' 张'].filter(Boolean).join(' · ')}</p>
    {!!saved && <p role="status">本次已保存并导出 {saved} 张。</p>}
    {!running && !warning && !!task.images?.length &&
      <AutoChatResults batch={task.job_ref} images={task.images} session={session} requested={requested} onSaved={setSaved}/>}
    {Object.keys(task.errors).length>0 && <p>异常摘要 · {Object.entries(task.errors).map(([key,count])=>key+' × '+count).join('，')}</p>}
    {!!warning && <p role="status">{warning}</p>}
    <fieldset disabled={!session.canSend || !!session.state.pending}>
      <div className="work-actions">
        {warning && <button onClick={()=>act('progress')}>刷新任务</button>}
        {running && task.status!=='canceling' &&
          <button onClick={()=>act('stop')}>停止任务</button>}
        {!!task.failed && <button onClick={()=>act('errors')}>查看失败原因</button>}
        {!running && !task.images?.length && <button onClick={()=>act('results')}>查看结果</button>}
        {!running && !warning && <>
          {!!task.failed && <button onClick={()=>act('retry_failed')}>重试失败项</button>}
          {!!task.untouched && <button onClick={()=>act('resume')}>继续未尝试</button>}
          {!!task.empty && <button onClick={()=>act('retry_empty')}>重试未检出</button>}

        </>}
      </div>
    </fieldset>
    {!running && session.openAnnotationOverview && <details className="intake-more"><summary>更多操作</summary>
      {!!task.ready && task.scheme!=='自动筛选单波段阈值' && <button disabled={!session.canSend || !!session.state.pending}
        onClick={()=>act('verify_task')}>重新核验</button>}
      <button disabled={!enabled || session.state.busy}
      onClick={session.openAnnotationOverview}>打开标注总览</button></details>}
  </section>;
}
