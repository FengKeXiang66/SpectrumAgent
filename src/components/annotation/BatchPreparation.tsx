import { useEffect, useRef, useState } from 'react';
import type { DatasetReference } from '../datasets/types.ts';
import { automatic, defaultClassMapping, type AutoModel } from './auto-api.ts';
import { preparation, preparationRunning, type PreparationJob } from './preparation-api.ts';
import type { AnnotationLevel } from './annotationLevels.ts';
import { describeAnnotationError, type Label, type SamView } from './types.ts';

type Props = { id: string; records: DatasetReference[]; projectId?: string; level: AnnotationLevel;
  view: SamView | null; labels: Label[]; disabled: boolean; blocked: boolean;
  onJob(job: PreparationJob): void; onNavigate(id: string, method: 'sam' | 'superpixels'): void };
const statusText = { queued: '等待串行队列', running: '正在准备', canceling: '正在停止', canceled: '已停止',
  completed: '准备结束', failed: '准备失败', interrupted: '上次准备已中断', empty: '尚未准备' };

export default function BatchPreparation({ id, records, projectId, level, view, labels, disabled, blocked, onJob, onNavigate }: Props) {
  const [job, setJob] = useState<PreparationJob | null>(null), [scope, setScope] = useState('all');
  const [loading, setLoading] = useState(true), [working, setWorking] = useState(false), [error, setError] = useState('');
  const [models, setModels] = useState<AutoModel[]>([]), [modelId, setModelId] = useState('');
  const [mapping, setMapping] = useState<Record<string, string>>({});
  const [radius, setRadius] = useState(1), [density, setDensity] = useState<8 | 16>(8), [minimum, setMinimum] = useState(16);
  const callbacks = useRef({ onJob, onNavigate }); callbacks.current = { onJob, onNavigate };
  const operation = useRef(false), mounted = useRef(true);
  const running = preparationRunning(job), model = models.find(item => item.id === modelId);
  const method = level === 'L2' ? 'sam' : 'superpixels';
  const locked = disabled || blocked || loading || working || running;
  const scopeIds = scope === 'current' ? [id] : records.map(item => item.id);
  const labelKey = labels.map(label => label.id).join(',');
  const receive = (value: PreparationJob) => { setJob(value); callbacks.current.onJob(value); };
  useEffect(() => {
    let stopped = false; mounted.current = true;
    void Promise.allSettled([preparation.read(id), automatic.models(id)]).then(([receipt, modelsResult]) => {
      if (stopped) return;
      if (receipt.status === 'fulfilled') receive(receipt.value);
      else setError(describeAnnotationError(receipt.reason));
      if (modelsResult.status === 'rejected') {
        setError(describeAnnotationError(modelsResult.reason)); return;
      }
      const listing = modelsResult.value; setModels(listing.items);
      try {
        const saved = JSON.parse(localStorage.getItem(`spectrum.annotation.auto.${projectId}`) ?? 'null');
        const remembered = listing.items.find(item => item.id === saved?.modelId);
        if (remembered) {
          setModelId(remembered.id);
          setMapping(Object.fromEntries(remembered.classes.flatMap(c => {
            const label = saved.mapping?.[c.id] ?? c.label_id;
            return labels.some(l => l.id === label) ? [[c.id, label]] : [];
          })));
        }
        if ([0,1,2,3,5,10].includes(saved?.radius)) setRadius(saved.radius);
        if ([8,16].includes(saved?.density)) setDensity(saved.density);
        if ([4,16,64,256].includes(saved?.minimum)) setMinimum(saved.minimum);
      } catch { /* Optional local preferences. */ }
    }).catch(e => { if (!stopped) setError(describeAnnotationError(e)); })
      .finally(() => { if (!stopped) setLoading(false); });
    return () => { stopped = true; mounted.current = false; };
  }, [id, projectId, labelKey]);
  useEffect(() => {
    let stopped = false, timer: ReturnType<typeof setTimeout>;
    const poll = async () => {
      try { const value = await preparation.read(id); if (!stopped) { receive(value); setError(''); } }
      catch (e) { if (!stopped) setError(describeAnnotationError(e)); }
      if (!stopped) timer = setTimeout(poll, 1200);
    };
    // Also discover tasks started from another workbench window.
    timer = setTimeout(poll, running ? 700 : 2500);
    return () => { stopped = true; clearTimeout(timer); };
  }, [id, running]);

  const perform = async (action: () => Promise<PreparationJob>) => {
    if (operation.current) return;
    operation.current = true; setWorking(true); setError('');
    try { const value = await action(); if (mounted.current) receive(value); }
    catch (e) {
      if (mounted.current) {
        setError(describeAnnotationError(e));
        try { const current = await preparation.read(id); if (mounted.current) receive(current); } catch { /* Original error remains. */ }
      }
    } finally { operation.current = false; if (mounted.current) setWorking(false); }
  };
  const start = () => {
    if (locked || level === 'L0' || !scopeIds.length || (method === 'sam' && !view)) return;
    if (method === 'sam') {
      try { localStorage.setItem(`spectrum.annotation.auto.${projectId}`, JSON.stringify({ modelId, mapping, radius, density, minimum })); }
      catch { /* Optional preferences. */ }
    }
    void perform(() => preparation.start(id, { request_id: crypto.randomUUID(), cube_ids: scopeIds, method,
      ...(method === 'sam' && view ? { sam: { revision: 0, view, model_id: modelId || null,
        class_mapping: modelId ? mapping : {}, edge_trim_radius: radius, points_per_side: density, min_pixels: minimum } } : {}) }));
  };
  const ready = job?.items.filter(row => row.status === 'ready') ?? [];
  const current = job?.items.find(row => row.cube_id === job.current_cube_id);
  const next = ready.find(row => row.cube_id === id) ?? ready.find(row => records.some(r => r.id === row.cube_id));
  const processed = job?.processed_count ?? 0, total = job?.total ?? 0;
  return <section className="annotation-preparation" aria-label="批量准备与进度">
    <div className="annotation-preparation-actions">
      <strong>提前准备</strong>
      {level === 'L0' ? <span>手工标注无需提前准备；切换 L1 或 L2 可批量生成选区。</span> : <>
        <span>{level === 'L2' ? 'L2 · SAM 自动选区' : 'L1 · 超像素'}</span>
        <label>范围<select value={scope} disabled={locked} onChange={e => setScope(e.target.value)}>
          <option value="all">本次标注范围 · {records.length} 张</option><option value="current">仅当前图片</option>
        </select></label>
        <button className="annotation-primary" disabled={locked || !scopeIds.length || (method === 'sam' && (!view || (!!model && model.classes.some(c => !mapping[c.id]))))}
          onClick={start}>{level === 'L2' ? '提前生成 SAM 区域' : '提前生成超像素'}</button>
      </>}
      {running && <span className="annotation-hint">当前任务结束或停止后，才能开始下一项准备。</span>}
    </div>
    {level === 'L2' && <details><summary>SAM 生成设置 · 默认自动去边，人工选类别</summary>
      <div className="annotation-auto-controls">
        <label>类别推荐<select value={modelId} disabled={locked} onChange={e => {
          setModelId(e.target.value); setMapping(defaultClassMapping(models.find(m => m.id === e.target.value)));
        }}><option value="">人工选择类别</option>{models.map(m => <option key={m.id} value={m.id}>{m.name}</option>)}</select></label>
        <label>去边宽度<select value={radius} disabled={locked} onChange={e => setRadius(Number(e.target.value))}>
          {[0,1,2,3,5,10].map(n => <option key={n} value={n}>{n ? `${n} 像素` : '关闭'}</option>)}</select></label>
        <label>搜索密度<select value={density} disabled={locked} onChange={e => setDensity(Number(e.target.value) as 8 | 16)}>
          <option value={8}>自动 · 未检出时细搜</option><option value={16}>细致搜索</option></select></label>
        <label>最小区域<select value={minimum} disabled={locked} onChange={e => setMinimum(Number(e.target.value))}>
          {[4,16,64,256].map(n => <option key={n} value={n}>{n} 像素</option>)}</select></label>
      </div>
      {model?.classes.map(c => <label key={c.id}>{c.name}<select value={mapping[c.id] ?? ''} disabled={locked}
        onChange={e => setMapping(previous => ({ ...previous, [c.id]: e.target.value }))}>
        <option value="">请选择项目标签</option>{labels.map(l => <option key={l.id} value={l.id}>{l.name}</option>)}</select></label>)}
      <p className="annotation-hint">使用当前显示的 RGB 波段与拉伸设置处理本批图片。波段不兼容的图片会单独报错。模型推荐仍需人工确认。</p>
    </details>}
    {job?.job_ref && <div className="annotation-preparation-progress" role="status" aria-live="polite">
      <div className="annotation-preparation-actions"><strong>{job.method === 'sam' ? 'SAM 自动选区' : '超像素'} · {statusText[job.status]}</strong>
        <span>已处理 {processed} / {total} 张 · {job.method === 'sam' ? '检出' : '就绪'} {job.ready_count ?? 0}{job.method === 'sam' ? ` · 未检出 ${job.empty_count ?? 0}` : ''} · 失败 {job.failed_count ?? 0}</span>
        {running ? <button disabled={working || job.status === 'canceling'} onClick={() => { void perform(() => preparation.cancel(id, job.job_ref!)); }}>
          {job.status === 'canceling' ? '正在停止…' : '停止准备'}</button> : ready.length < total && <button disabled={disabled || blocked || working}
          onClick={() => { void perform(() => preparation.retry(id, job.job_ref!)); }}>重试未就绪项</button>}
        {next && next.cube_id !== id && <button disabled={disabled || blocked || working} onClick={() => callbacks.current.onNavigate(next.cube_id, job.method!)}>核对已就绪图片</button>}
      </div>
      <progress aria-label="批量准备进度" max={Math.max(1, total)} value={processed} />
      {current && <p>当前：{current.display_name}{job.detail ? ` · ${job.detail.phase} · ${job.detail.completed} / ${job.detail.total} 个搜索点` : ''}</p>}
      {job.status === 'canceling' && <p>正在停止 SAM 搜索，或等待当前超像素图片处理结束；已完成结果保留。</p>}
      {(running || (job.empty_count ?? 0) > 0) && <p className="annotation-hint">{(job.empty_count ?? 0) > 0 ? '未检出的图片尚无可核对区域，可重试或切换 L1 点选物体。' : '准备过程不赋类，核对类别并保存后才计入区域标注。'}</p>}
      <details><summary>逐图结果与失败原因</summary><ul className="annotation-preparation-results">{job.items.map(row => <li key={row.cube_id}>
        <span>{row.display_name} · {({ pending: '等待', processing: '处理中', ready: '可核对', no_candidates: '未检出目标', failed: '失败', not_attempted: '未处理' })[row.status]}
          {row.candidate_count !== undefined ? row.candidate_count === 0 && row.covered_count ? ' · 已有标注覆盖' : ` · ${row.candidate_count} 个候选` : ''}{row.error ? ` · ${row.error.detail}` : ''}</span>
        {['ready','no_candidates'].includes(row.status) && row.cube_id !== id && records.some(r => r.id === row.cube_id) && <button disabled={disabled || blocked || working}
          onClick={() => callbacks.current.onNavigate(row.cube_id, job.method!)}>打开核对</button>}
      </li>)}</ul></details>
      {job.error && <p role="alert">{job.error.detail}</p>}
    </div>}
    {blocked && <p className="annotation-hint">请先确认或清除当前未提交的手工选区。</p>}
    {error && <p className="annotation-error" role="alert">{error}<button disabled={working} onClick={() => { void perform(() => preparation.read(id)); }}>重新读取任务</button></p>}
  </section>;
}
