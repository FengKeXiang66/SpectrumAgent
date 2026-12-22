import { useEffect, useRef, useState } from 'react';
import { automatic, autoRunning, unresolved, type AutoJob } from './auto-api.ts';
import { describeAnnotationError, type ReviewPreview } from './types.ts';

export type AutoImageState = {
  cube?: string; jobRef?: string; revision?: number; imageLabel?: string;
  pending: number; status: string; saved?: boolean; checked?: boolean;
};

type Props = {
  id: string; disabled: boolean; refreshVersion: string; api?: typeof automatic;
  onPreview(value: ReviewPreview | null): void;
  onState(value: AutoImageState): void;
  onBusy(value: boolean): void;
  onApplied(): Promise<void>;
};

export default function AutomaticPanel(props: Props) {
  const { id, disabled, refreshVersion, api = automatic } = props;
  const callbacks = useRef(props);
  callbacks.current = props;
  const [job, setJob] = useState<AutoJob | null>(null);
  const [error, setError] = useState('');
  const [retry, setRetry] = useState(0);
  const [loading, setLoading] = useState(true);
  const [writing, setWriting] = useState(false);
  const restored = useRef<string | undefined>(undefined);

  useEffect(() => {
    let stopped = false;
    let timer: ReturnType<typeof setTimeout>;
    async function load() {
      try {
        const value = await api.read(id);
        if (stopped) return;
        const revision = value.current_revision;
        const key = value.job_ref + '/' + revision;
        if (value.status === 'ready' && value.replace_saved && !value.saved_revision && restored.current !== key) {
          restored.current = key;
          await callbacks.current.onApplied();
          if (stopped) return;
        }
        setJob(value);
        callbacks.current.onState({
          cube: id, imageLabel: value.image_label_id, jobRef: value.job_ref ?? undefined, revision,
          status: value.status, saved: revision !== undefined && value.saved_revision === revision,
          checked: value.image_review?.status === 'checked' && value.image_review.revision === revision,
          pending: value.candidates.filter(c => unresolved(c) && c.pixel_count > 0).length,
        });
        if (autoRunning(value)) timer = setTimeout(load, 1000);
        const overlay = value.status === 'ready' && value.job_ref && !value.needs_refresh
          ? await api.preview(id, value.job_ref) : null;
        if (stopped) return;
        if (overlay && (!overlay.erase_key || overlay.revision !== revision)) throw new Error('标注已变化，请刷新画布');
        callbacks.current.onPreview(overlay);
        setError('');
      } catch (failure) {
        if (!stopped) {
          callbacks.current.onPreview(null);
          setError(describeAnnotationError(failure));
        }
      } finally {
        if (!stopped) setLoading(false);
      }
    }
    setLoading(true);
    void load();
    return () => { stopped = true; clearTimeout(timer); };
  }, [api, id, refreshVersion, retry]);

  useEffect(() => {
    callbacks.current.onBusy(writing || (loading && !job));
    return () => callbacks.current.onBusy(false);
  }, [writing, loading, job]);
  useEffect(() => () => callbacks.current.onPreview(null), []);

  async function change(action: 'expand_limit' | 'discard') {
    if (!job?.job_ref || job.current_revision === undefined || writing) return;
    if (action === 'discard' && !window.confirm('放弃本轮编辑并恢复开始前的草稿？已保存的文件保持不变。')) return;
    if (action === 'expand_limit' && job.has_review_edits && !window.confirm('保留已有编辑并重新生成其余区域？')) return;
    setWriting(true);
    try {
      await api.decide(id, {job_ref:job.job_ref, revision:job.current_revision, action});
      await callbacks.current.onApplied();
      setRetry(n => n + 1);
    } catch (failure) {
      setError(describeAnnotationError(failure));
    } finally { setWriting(false); }
  }

  const locked = disabled || writing || loading;
  return <div className="annotation-auto-review-status" aria-label="自动标注状态">
    {error && <p role="alert">{error} <button disabled={locked} onClick={()=>setRetry(n=>n+1)}>刷新画布</button></p>}
    {loading && <p role="status">正在载入标注…</p>}
    {autoRunning(job) && <p role="status">{job?.phase} · {job?.completed} / {job?.total}</p>}
    {job?.error && <p role="alert">{job.error.detail}</p>}
    {job?.needs_refresh && <p role="alert">{job.needs_refresh}</p>}
    {job?.status === 'ready' && job.statistics?.at_limit && <>
      <p role="alert">已达自动分割上限，可能有遗漏。可在画布上补标。</p>
      {job.expand_limit && <button disabled={locked} onClick={()=>void change('expand_limit')}>提高上限并重新生成</button>}
    </>}
    {job?.job_ref && !autoRunning(job) && (job.saved_revision === undefined || job.saved_revision !== job.current_revision) &&
      <button disabled={locked} onClick={()=>void change('discard')}>放弃本轮</button>}
  </div>;
}
