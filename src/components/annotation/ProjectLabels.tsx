import { useEffect, useState } from 'react';
import { annotations } from './api.ts';
import { describeAnnotationError, type AnnotationApi, type LabelSchema, type Project } from './types.ts';
import { orderedLabels } from './working.ts';
import LabelPanel from './LabelPanel.tsx';
import type { FolderSource } from './folderNames.ts';
import './annotation.css';
import './annotation-skin.css';

export default function ProjectLabels({ api = annotations, records = [], onOpenData }: {
  api?: AnnotationApi; records?: readonly FolderSource[]; onOpenData(): void;
}) {
  const [projects, setProjects] = useState<Project[]>([]), [project, setProject] = useState('');
  const [schemas, setSchemas] = useState<LabelSchema[]>([]), [selected, setSelected] = useState<string | null>(null);
  const [busy, setBusy] = useState(true), [error, setError] = useState('');
  useEffect(() => {
    let live = true;
    void api.projects().then(rows => { if (live) { setProjects(rows); setProject(rows[0]?.id ?? ''); } })
      .catch(failure => { if (live) setError(describeAnnotationError(failure)); })
      .finally(() => { if (live) setBusy(false); });
    return () => { live = false; };
  }, [api]);
  useEffect(() => {
    if (!project) return;
    let live = true;
    setBusy(true); setSchemas([]); setSelected(null); setError('');
    void api.labels(project).then(rows => { if (live) setSchemas(rows); })
      .catch(failure => { if (live) setError(describeAnnotationError(failure)); })
      .finally(() => { if (live) setBusy(false); });
    return () => { live = false; };
  }, [api, project]);
  const mutate = async (operation: () => Promise<unknown>) => {
    setBusy(true); setError('');
    try {
      await operation();
      const tree = await api.labels(project);
      setSchemas(tree);
      setSelected(value => orderedLabels(tree).some(label => label.id === value) ? value : null);
    } finally { setBusy(false); }
  };
  return <section className="annotation-workbench ui-page aw-empty" aria-label="标注工作台">
    <div className="aw-start">
      <h2>从一张图片开始标注</h2>
      <p>导入光谱图像后，自动识别物体轮廓，核对类别后再确认保存。</p>
      <button type="button" className="annotation-primary" onClick={onOpenData}>前往数据页选择图片</button>
    </div>
    <p>{project ? '也可以提前添加项目标签。' : '请先打开项目。'}</p>
    {projects.length > 1 && <label>项目<select value={project} disabled={busy} onChange={event => setProject(event.target.value)}>
      {projects.map(row => <option key={row.id} value={row.id}>{row.name}</option>)}
    </select></label>}
    {error && <p role="alert" className="annotation-error">{error}</p>}
    {project && <LabelPanel key={project} labels={orderedLabels(schemas)} selectedId={selected}
      folders={{ records, confirm: names => mutate(() => api.ensureLabels(project, names)) }}
      disabled={busy} onSelect={setSelected} onCreate={(name, color_hex) => mutate(async () => {
        const label = await api.addLabel({ project_id: project, name, color_hex });
        if (!Array.isArray(label) && 'color_hex' in label) setSelected(label.id);
      })}
      onDelete={id => mutate(() => api.deleteLabel(id))} />}
    {busy && <p role="status">正在读取标签…</p>}
  </section>;
}
