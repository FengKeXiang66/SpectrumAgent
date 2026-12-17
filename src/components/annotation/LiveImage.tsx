import { useEffect, useRef, useState } from 'react';
import type { DatasetTransport } from '../datasets/types.ts';
import { automatic } from './auto-api.ts';
import type { ReviewPreview } from './types.ts';
import type { PreparationItem } from './preparation-api.ts';

export type LiveLabels = Pick<ReviewPreview, 'legend'|'unassigned'> & {reference:string};

export function LiveLegend({labels}:{labels:LiveLabels}) {
  return <div className="aw-live-legend" aria-label="大图标注类别">
    <strong>当前结果</strong>
    <div className="aw-assigned-labels">
      {labels.legend?.map(row=><span key={row.id}>
        <i style={{backgroundColor:row.color}}/>{row.name} × {row.count}
      </span>)}
      {!!labels.unassigned && <span><i style={{backgroundColor:'#22d3ee'}}/>待指定 × {labels.unassigned}</span>}
      {!labels.legend?.length && !labels.unassigned && <small>没有待标注区域</small>}
    </div>
  </div>;
}

export type LiveStage = {
  cube: string; phase: 'original' | 'search' | 'result'; labels?: LiveLabels;
};

// Keep one base image mounted from the original through the final mask.
// Dwell times start after image decoding, independently of the polling cadence.
export default function LiveImage({ item, datasets, search, onStage, onAdvance }: {
  item: PreparationItem; datasets: DatasetTransport; search?: string;
  onStage(stage: LiveStage): void; onAdvance(): void;
}) {
  const id = item.cube_id;
  const settled = item.status !== 'pending' && item.status !== 'processing';
  const reference = item.status === 'ready' && item.candidate_count !== 0 ? item.auto_job_ref : undefined;
  const [base, setBase] = useState('');
  const [baseReady, setBaseReady] = useState(false);
  const [showProcess, setShowProcess] = useState(false);
  const [lastSearch, setLastSearch] = useState('');
  const [overlay, setOverlay] = useState<ReviewPreview>();
  const [painted, setPainted] = useState(false);
  const [error, setError] = useState('');
  const advance = useRef(onAdvance);
  advance.current = onAdvance;

  useEffect(() => {
    let current = true;
    void datasets.preview(id, { bands: 'auto', stretch: 'auto', size: 'full' })
      .then(image => { if (current) setBase(image.png_base64); })
      .catch(() => { if (current) setError('本图预览暂不可用，标注任务不受影响'); });
    return () => { current = false; };
  }, [datasets, id]);

  useEffect(() => {
    if (!reference) return;
    let current = true;
    void automatic.preview(id, reference)
      .then(image => { if (current) setOverlay(image); })
      .catch(() => { if (current) setError('轮廓暂不可用，请在核查时查看'); });
    return () => { current = false; };
  }, [id, reference]);

  useEffect(() => {
    if (search) setLastSearch(search);
  }, [search]);
  useEffect(() => {
    if (!baseReady) return;
    const timer = setTimeout(() => setShowProcess(true), 650);
    return () => clearTimeout(timer);
  }, [baseReady]);

  const finished = settled && (!!error || (showProcess && (!reference || painted)));
  const phase = finished ? 'result' : showProcess ? 'search' : 'original';
  useEffect(() => {
    onStage({ cube: id, phase, labels: finished && reference && overlay && painted && !error
      ? {reference, legend:overlay.legend, unassigned:overlay.unassigned} : undefined });
  }, [id, phase, finished, reference, overlay, painted, error, onStage]);
  useEffect(() => {
    if (!finished) return;
    const timer = setTimeout(() => advance.current(), 1800);
    return () => clearTimeout(timer);
  }, [finished]);

  const caption = error || (!baseReady ? '正在读取图片…' : !showProcess ? '原图'
    : item.status === 'failed' ? '标注失败' : item.status === 'no_candidates' ? '未检出目标'
    : finished ? (reference ? '标注结果 · 待核查' : '无新增区域')
    : item.reused_contours ? '正在复用轮廓' : settled ? '正在叠加标注' : '正在搜索物体');
  return <figure className={'aw-live-' + phase}>
    <div className="aw-live-image">
      {base && <img src={'data:image/png;base64,' + base} alt={item.display_name}
        onLoad={() => setBaseReady(true)} onError={() => setError('原图预览暂不可用')}/>}
      {showProcess && !finished && lastSearch &&
        <img src={'data:image/png;base64,' + lastSearch} alt="实时搜索点与初步轮廓"/>}
      {showProcess && overlay && <img className="aw-result-overlay"
        src={'data:image/png;base64,' + overlay.png_base64} alt="待核查轮廓"
        onLoad={() => setPainted(true)} onError={() => setError('轮廓暂不可用，请在核查时查看')}/>}
    </div>
    <figcaption>{caption}</figcaption>
  </figure>;
}
