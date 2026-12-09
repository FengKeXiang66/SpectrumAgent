import { useState } from 'react';
import type { AssistantSession } from './useSession';
import { guideFill, guideUndo, operatorGroups, workflowGuide,
  type GuideAction, type GuideFill, type GuideTaskStatuses } from './workflow-guide';

export function GuideActions({ items, disabled, fill }: {
  items: GuideAction[]; disabled: boolean; fill(prompt: string): void;
}) {
  return <div className="guide-actions">{items.map(item =>
    <button type="button" key={item.label} disabled={disabled} onClick={() => fill(item.prompt)}>
      <span>{item.label}</span>{item.badge && <small>{item.badge}</small>}
    </button>)}</div>;
}

export default function WorkflowGuidePanel({ session, tasks, onFill }: {
  session: AssistantSession; tasks?: GuideTaskStatuses; onFill(prompt: string): void;
}) {
  const [lastFill, setLastFill] = useState<GuideFill | null>(null);
  const { stage, steps, actions, note } = workflowGuide(session, tasks);
  if (stage === 'no_project') return <p className="guide-note">{note}</p>;

  const editing = stage === 'training_draft_incomplete' || stage === 'training_draft_ready';
  const disabled = !session.canSend || !!session.state.pending;
  const previous = guideUndo(session.content, lastFill);
  const fill = (prompt: string) => {
    setLastFill(guideFill(session.content, prompt, lastFill));
    onFill(prompt);
  };
  const groups = operatorGroups.map(({title, actions: items}) =>
    <section key={title} className="guide-group">
      <h4>{title}</h4><GuideActions items={items} disabled={disabled || !editing} fill={fill}/>
    </section>);

  return <div className="workflow-guide" data-stage={stage}>
    {session.content === lastFill?.prompt && <div className="guide-fill-note" role="status">
      <span>已填入输入框，可直接编辑或按回车发送</span>
      {previous !== undefined && <button type="button" disabled={disabled} onClick={() => {
        onFill(previous);
        setLastFill(null);
      }}>撤销</button>}
    </div>}
    <ol className="guide-progress" aria-label="工作进度">
      {steps.map(({label, status}) => <li key={label} data-status={status}
        aria-current={status === 'current' ? 'step' : undefined}>
        <span aria-hidden="true">{status === 'done' ? '✓' : status === 'current' ? '●' : '○'}</span>
        {label}
      </li>)}
    </ol>
    <section className="guide-priority">
      <h3>当下优先建议</h3>
      <p className="guide-note">{note}</p>
      {!!actions.length && <GuideActions items={actions} disabled={disabled} fill={fill}/>}
    </section>
    {editing ? <section className="guide-operators" aria-label="当前阶段可用算子与模型">
      <h3>当前阶段可用算子与模型</h3>{groups}
    </section> : <details className="guide-operators">
      <summary>全部已支持算子与模型速查</summary>
      <p className="guide-note">建立训练方案后可一键填入。</p>{groups}
    </details>}
  </div>;
}
