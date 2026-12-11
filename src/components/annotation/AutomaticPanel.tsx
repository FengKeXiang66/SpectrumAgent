import { useEffect, useRef, useState } from 'react';
import { automatic, autoRunning, defaultClassMapping, type AutoJob, type AutoModel } from './auto-api.ts';
import { drafts } from './draft-api.ts';
import { describeAnnotationError, type Label, type ReviewPreview, type SamView } from './types.ts';

export type AutoReviewController = { accept(labelId: string): void; reject(): void; pick(point: [number, number]): void };
export type AutoReviewState = { pending: number; accepted: number; selected: boolean; status: string };

type Props = { id: string; projectId?: string; labels: Label[]; view: SamView | null; disabled: boolean; blocked: boolean;
  onPreview(value: ReviewPreview | null): void; onBusy(value: boolean): void; onApplied(): Promise<void>;
  api?: typeof automatic; reviewOnly?: boolean; refreshVersion?: string;
  onController?(value: AutoReviewController | null): void; onState?(value: AutoReviewState): void };

export default function AutomaticPanel({ id, projectId, labels, view, disabled, blocked, onPreview, onBusy, onApplied, api = automatic, reviewOnly = false, refreshVersion, onController, onState }: Props) {
  const [models, setModels] = useState<AutoModel[]>([]), [modelId, setModelId] = useState('');
  const [mapping, setMapping] = useState<Record<string, string>>({});
  const [job, setJob] = useState<AutoJob | null>(null), [selected, setSelected] = useState('');
  const [labelId, setLabelId] = useState(''), [error, setError] = useState('');
  const [working, setWorking] = useState(false), [loading, setLoading] = useState(true);
  const [radius, setRadius] = useState(1), [density, setDensity] = useState<8 | 16>(8);
  const [minimum, setMinimum] = useState(16), [poll, setPoll] = useState(0);
  const callbacks = useRef({ onPreview, onBusy, onApplied, onController, onState }); callbacks.current = { onPreview, onBusy, onApplied, onController, onState };
  const alive = useRef(true), operation = useRef(false);
  const running = autoRunning(job), locked = disabled || working || running || blocked || loading;
  const candidate = job?.candidates.find(c => c.candidate_ref === selected && c.status === 'pending');
  const pending = job?.candidates.filter(c => c.status === 'pending') ?? [];
  const model = models.find(m => m.id === modelId);
  useEffect(() => {
    if (reviewOnly && !candidate && pending.length) setSelected(pending[0].candidate_ref);
  }, [reviewOnly, job, candidate]);

  useEffect(() => {
    alive.current = true;
    let stopped = false;
    void Promise.all([api.models(id), api.read(id)]).then(([listing, current]) => {
      if (stopped) return;
      setModels(listing.items); setJob(current);
      try {
        const saved = JSON.parse(localStorage.getItem(`spectrum.annotation.auto.${projectId}`) ?? 'null');
        const remembered = listing.items.find(m => m.id === saved?.modelId);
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
      } catch { /* Preferences are optional; all mappings are revalidated by the backend. */ }
    }).catch(e => { if (!stopped) setError(describeAnnotationError(e)); })
      .finally(() => { if (!stopped) setLoading(false); });
    return () => { stopped = true; alive.current = false; callbacks.current.onBusy(false); callbacks.current.onPreview(null); };
  }, [id, projectId, api]);
  useEffect(() => { callbacks.current.onBusy(working || (!reviewOnly && running) || loading); }, [working, running, loading, reviewOnly]);
  useEffect(() => {
    if (!refreshVersion) return;
    let stopped = false;
    void api.read(id).then(value => { if (!stopped) setJob(value); }).catch(e => { if (!stopped) setError(describeAnnotationError(e)); });
    return () => { stopped = true; };
  }, [id, api, refreshVersion]);
  useEffect(() => {
    if (!running || !job?.job_ref) return;
    let stopped = false;
    const timer = setTimeout(() => {
      void api.read(id, job.job_ref!).then(value => { if (!stopped) { setJob(value); setError(''); } })
        .catch(e => { if (!stopped) setError(describeAnnotationError(e)); })
        .finally(() => { if (!stopped) setPoll(n => n + 1); });
    }, 1000);
    return () => { stopped = true; clearTimeout(timer); };
  }, [id, api, running, job?.job_ref, poll]);
  useEffect(() => {
    let stopped = false;
    callbacks.current.onPreview(null);
    if (job?.status !== 'ready' || !job.job_ref) return;
    void api.preview(id, job.job_ref, candidate?.candidate_ref).then(value => {
      if (!stopped) callbacks.current.onPreview(value);
    }).catch(e => { if (!stopped) setError(describeAnnotationError(e)); });
    return () => { stopped = true; };
  }, [id, api, job, candidate?.candidate_ref]);
  useEffect(() => { setLabelId(candidate?.recommendation.label_id ?? ''); }, [candidate?.candidate_ref]);

  const perform = async (action: () => Promise<void>) => {
    if (operation.current) return;
    operation.current = true; setWorking(true); setError('');
    try { await action(); }
    catch (e) {
      if (alive.current) {
        setError(describeAnnotationError(e));
        // A failed HTTP receipt may follow a committed review. Recover server truth.
        try { setJob(await api.read(id, job?.job_ref ?? undefined)); await callbacks.current.onApplied(); } catch { /* Keep original error. */ }
      }
    } finally { operation.current = false; if (alive.current) setWorking(false); }
  };
  const generate = () => {
    if (locked || !view) return;
    void perform(async () => {
      const current = await drafts.get(id);
      const result = await api.start(id, { revision: current.revision, view, model_id: modelId || null,
        class_mapping: modelId ? mapping : {}, edge_trim_radius: radius, points_per_side: density, min_pixels: minimum });
      try { localStorage.setItem(`spectrum.annotation.auto.${projectId}`, JSON.stringify({ modelId, mapping, radius, density, minimum })); }
      catch { /* Preference persistence never blocks generation. */ }
      if (alive.current) { setSelected(''); setJob(await api.read(id, result.job_ref)); }
    });
  };
  const review = (action: 'accept' | 'reject', chosenLabel = labelId) => {
    if (locked || !candidate || !job?.job_ref || (action === 'accept' && !chosenLabel)) return;
    void perform(async () => {
      const current = await drafts.get(id);
      await api.review(id, { job_ref: job.job_ref!, candidate_ref: candidate.candidate_ref,
        revision: current.revision, action, ...(action === 'accept' ? { label_id: chosenLabel } : {}) });
      if (!alive.current) return;
      const next = await api.read(id, job.job_ref!);
      setJob(next); setSelected(next.candidates.find(c => c.status === 'pending')?.candidate_ref ?? '');
      await callbacks.current.onApplied();
    });
  };
  useEffect(() => {
    callbacks.current.onController?.({ accept: label => review('accept', label), reject: () => review('reject'),
      pick: point => { if (locked || !job?.job_ref) return; void perform(async () => {
        const result = await api.pick(id, job.job_ref!, point);
        if (alive.current && result.candidate_ref) setSelected(result.candidate_ref);
      }); } });
    return () => callbacks.current.onController?.(null);
  }, [job, selected, locked, id, api]);
  useEffect(() => { callbacks.current.onState?.({ pending: pending.length, accepted: job?.candidates.filter(c => c.status === 'accepted').length ?? 0,
    selected: !!candidate, status: job?.status ?? 'empty' }); }, [job, candidate]);

  if (reviewOnly) return <div className="annotation-auto-review-status" aria-label="L2 区域核对">
    {error || job?.error ? <p role="alert">{error || job?.error?.detail}</p> :
      <p role="status">{loading ? '正在读取候选…' : running ? '正在搜索物体，完成后可在画布上核对。' : job?.status === 'ready' ?
        pending.length ? `待核对 ${pending.length} 个 · 黄色斜纹与“当前待标”角标标出当前物体，点击左侧标签（或数字键）确认；点击其他物体可切换。` :
          job.candidates.length ? '本图候选已核对完成，可在下方保存并继续。' : job.covered_count ? '检出目标已被现有标注覆盖，可查看画布；修改区域请切换 L0。' : '本图未检出可用目标，可在顶部重试，或切换 L1 点选物体。' :
        '请在顶部提前生成 SAM 区域。'}</p>}
  </div>;

  return <section className="annotation-auto" aria-label="L2 半自动标注">
    <p>一键找出物体并去边，再核对类别。确认后的区域进入现有标注；已有标注不会被覆盖。</p>
    {!reviewOnly && <><div className="annotation-auto-controls">
      <label>类别推荐<select value={modelId} disabled={locked} onChange={e => {
        setModelId(e.target.value); setMapping(defaultClassMapping(models.find(m => m.id === e.target.value)));
      }}><option value="">自动选区，人工选类别</option>{models.map(m => <option key={m.id} value={m.id}>{m.name}</option>)}</select></label>
      <button className="annotation-primary" disabled={locked || !view || (!!model && model.classes.some(c => !mapping[c.id]))}
        onClick={generate}>{job?.status === 'ready' ? '重新生成候选' : '生成本图候选'}</button>
      {running && job?.job_ref && <button disabled={working || job.status === 'canceling'} onClick={() => {
        void perform(async () => { const value = await api.cancel(id, job.job_ref!); if (alive.current) setJob(value); });
      }}>{job.status === 'canceling' ? '正在取消…' : '取消生成'}</button>}
      <button disabled={working || loading} onClick={() => { void perform(async () => { setJob(await api.read(id)); }); }}>重新读取任务</button>
    </div>
    {!loading && !models.length && <p className="annotation-hint">当前项目没有可复用的归档分类模型。仍可自动生成选区，再人工赋类。</p>}
    {model && <details open={model.classes.some(c => !mapping[c.id])}><summary>核对模型类别对应关系</summary>
      {model.classes.map(c => <label key={c.id}>{c.name}<select value={mapping[c.id] ?? ''} disabled={locked}
        onChange={e => setMapping(previous => ({ ...previous, [c.id]: e.target.value }))}>
        <option value="">请选择项目标签</option>{labels.map(l => <option key={l.id} value={l.id}>{l.name}</option>)}
      </select></label>)}<p className="annotation-hint">推荐分数未经正确率校准，本阶段均需人工确认。</p></details>}
    <details><summary>生成设置</summary><div className="annotation-auto-controls">
      <label>去边宽度<select disabled={locked} value={radius} onChange={e => setRadius(Number(e.target.value))}>
        {[0, 1, 2, 3, 5, 10].map(n => <option key={n} value={n}>{n ? `${n} 像素` : '关闭'}</option>)}</select></label>
      <label>搜索密度<select disabled={locked} value={density} onChange={e => setDensity(Number(e.target.value) as 8 | 16)}>
        <option value={8}>快速 · 8×8</option><option value={16}>细致 · 16×16</option></select></label>
      <label>最小有效区域<select disabled={locked} value={minimum} onChange={e => setMinimum(Number(e.target.value))}>
        {[4, 16, 64, 256].map(n => <option key={n} value={n}>{n} 像素</option>)}</select></label>
    </div></details></>}
    {blocked && <p role="status">请先确认或清除手工选区，再生成或核对候选。</p>}
    {running && !reviewOnly && <p role="status">{job?.phase} · {job?.completed ?? 0} / {job?.total ?? 0} 个搜索点。CPU 生成可能需要一段时间。</p>}
    {reviewOnly && job?.status === 'empty' && <p>请在顶部点击“提前生成 SAM 区域”，完成后在此核对候选。</p>}
    {job?.error && <p role="alert">{job.error.code}：{job.error.detail}</p>}
    {job?.status === 'interrupted' && <p role="status">上次生成被中断，已有标注保留，请重新生成。</p>}
    {job?.status === 'canceled' && <p role="status">生成已取消，已有标注保留。</p>}
    {error && <p className="annotation-error" role="alert">{error}</p>}
    {job?.status === 'ready' && <>
      <p className="annotation-hint">本轮类别推荐：{job.model?.name ?? '人工选类别'}。更换模型或设置后，重新生成才会更新候选。</p>
      <p role="status">待核对 {pending.length} 个 · 已确认 {job.candidates.filter(c => c.status === 'accepted').length} 个 · 已拒绝 {job.candidates.filter(c => c.status === 'rejected').length} 个</p>
      {!job.candidates.length && <p>未找到可用区域。可增加搜索密度、减小去边宽度或使用 L1 辅助标注。</p>}
      <div className="annotation-auto-candidates" aria-label="自动生成的待核对区域">
        <button disabled={locked} aria-pressed={!selected} onClick={() => setSelected('')}>查看全部</button>
        {pending.map((c, index) => <button key={c.candidate_ref} disabled={locked} aria-pressed={selected === c.candidate_ref}
          onClick={() => setSelected(c.candidate_ref)}>区域 {index + 1} · {labels.find(l => l.id === c.recommendation.label_id)?.name ?? '待定'} · {c.pixel_count} px</button>)}
      </div>
      {candidate && <div className="annotation-auto-review">
        <p>{candidate.recommendation.reason}{candidate.recommendation.agreement !== undefined && ` · 区域内类别一致率 ${(candidate.recommendation.agreement*100).toFixed(1)}%（并非正确率）`}</p>
        {candidate.recommendation.valid_pixels !== undefined && <p className="annotation-hint">通过光谱及邻域检查的像素：{candidate.recommendation.valid_pixels} / {candidate.pixel_count}</p>}
        <label>核对类别<select value={labelId} disabled={locked} onChange={e => setLabelId(e.target.value)}>
          <option value="">请选择类别</option>{labels.map(l => <option key={l.id} value={l.id}>{l.name}</option>)}
        </select></label>
        <button className="annotation-primary" disabled={locked || !labelId} onClick={() => review('accept')}>确认并下一个</button>
        <button disabled={locked} onClick={() => review('reject')}>拒绝此区域</button>
        <p className="annotation-hint">黄色斜纹为当前待标区域，黑黄轮廓标出物体边缘；淡青色为其他待核对区域。角标仅用于定位。需要重画时可拒绝候选，再切换到 L0 补画或修边。核对完后在画布下方保存并继续，最后一张点击“完成”。</p>
      </div>}
    </>}
  </section>;
}
