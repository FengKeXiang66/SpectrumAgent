import type { ReactNode } from 'react';

// Sharing the layout must not give a draft permission to run. Each domain supplies
// its own authorized controls, review receipt and complete configuration.
export default function DraftReview({label, todo, changes, notice, children, actions, details}: {
  label: string;
  todo?: string;
  changes: ReactNode[];
  notice?: ReactNode;
  children: ReactNode;
  actions?: ReactNode;
  details: ReactNode;
}) {
  return <section className="draft-review" aria-label={label}>
    {notice}
    {todo && <p className="draft-todo">{todo}</p>}
    {changes.length > 0 && <section className="draft-changes" aria-label="本轮变更">
      {changes.length > 3
        ? <details><summary>本轮变更 · {changes.length} 项，展开对比</summary><ul>{changes}</ul></details>
        : <><strong>本轮变更</strong><ul>{changes}</ul></>}
    </section>}
    {children}
    {actions && <div className="work-actions draft-actions">{actions}</div>}
    {details}
  </section>;
}
