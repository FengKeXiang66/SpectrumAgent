import type { AssistantSession } from './useSession';
import { labels } from './goal-state';

const flows={experiment:'训练',study:'寻优',inference:'推理'};

export default function GoalPanel({session}:{session:AssistantSession}) {
  const {state,error,notice,stop,stopping}=session.goals;
  if(!state)return error?<p role="alert">{error}</p>:null;
  const last=state.instructions.at(-1);
  const resolving=state.instructions.some(i=>i.status==='interrupted'||i.status==='clarify');
  return <div style={{maxHeight:'12rem',overflowY:'auto',overflowWrap:'anywhere'}}>
    {state.goal_version>0&&<details>
      <summary>科研目标 v{state.goal_version} · {state.constraints.at(-1)?.slice(0,52) || state.objective?.slice(0,52)}</summary>
      <p>{state.objective}</p>
      {state.constraints.map((text,index)=><p key={index}>v{state.goal_version-state.constraints.length+index+1} · {text}</p>)}
    </details>}
    {last&&<details key={last.seq} open={state.paused||!!last.answer}>
      <summary role="status">插话 · {labels[last.status]} · {last.content.slice(0,48)}</summary>
      {state.instructions.slice().reverse().map(row=><div key={row.request_id}>
        <strong>{labels[row.status]} {row.result_version!=null?'· v'+row.result_version:''}</strong> {row.content}
        {row.answer&&<p style={{whiteSpace:'pre-wrap'}}>{row.answer}</p>}
        {row.status==='pending'&&row.mode==='message'&&<button type="button" disabled={!!stopping}
          onClick={()=>void stop(row.request_id)}>停止插话回复</button>}
      </div>)}
    </details>}
    {resolving&&<button type="button" disabled={!session.interruptReady}
      onClick={()=>void session.sendInstruction('keep')}>保持原目标并解除暂停</button>}
    {state.tasks.map(task=><div key={task.task_id}>
      {flows[task.flow]} · {task.status==='queued'?'排队中':'运行中'} · {task.goal_version==null?'旧任务':'v'+task.goal_version}
      <button type="button" disabled={!session.enabled||!!stopping} onClick={()=>void stop(task)}>
        {stopping===task.task_id?'正在请求停止…':'停止此计算'}</button>
    </div>)}
    {(session.interrupting||!!state.tasks.length)&&<small>改目标会使旧计划失效。停止回复或改目标均不停止已开始的计算。</small>}
    {notice&&<p role="status">{notice}</p>}
    {error&&<p role="alert">{error}</p>}
  </div>;
}
