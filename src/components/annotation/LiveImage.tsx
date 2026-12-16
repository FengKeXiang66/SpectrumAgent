import { useEffect, useState } from 'react';
import type { DatasetTransport } from '../datasets/types.ts';
import { automatic } from './auto-api.ts';
import type { PreparationItem } from './preparation-api.ts';

// Read-only previews never select a dataset or replace the editor's draft.
// The parent keys each frame by batch and image so late PNGs stay with their own image.
export default function LiveImage({ item, datasets, mode }: {
  item: PreparationItem; datasets: DatasetTransport; mode: 'initial' | 'result' | 'current';
}) {
  const [base, setBase] = useState('');
  const [overlay, setOverlay] = useState('');
  const [error, setError] = useState('');
  const id = item.cube_id, reference = mode === 'result' ? item.auto_job_ref : undefined;
  useEffect(() => {
    let current = true;
    void datasets.preview(id, { bands: 'auto', stretch: 'auto', size: mode === 'current' ? 'preview' : 'full' })
      .then(image => { if (current) setBase(image.png_base64); })
      .catch(() => { if (current) setError('本图预览暂不可用，标注任务不受影响'); });
    if (reference) {
      void automatic.preview(id, reference)
        .then(image => { if (current) setOverlay(image.png_base64); })
        .catch(() => { if (current) setError('轮廓暂不可用，请在核查时查看'); });
    }
    return () => { current = false; };
  }, [datasets, id, reference, mode]);
  const loaded = base && (!reference || overlay || error);
  return <figure className={'aw-live-' + mode}>
    <div className="aw-live-image">
      {loaded && <img src={'data:image/png;base64,' + base} alt={item.display_name}/>}
      {base && overlay && <img src={'data:image/png;base64,' + overlay} alt="待核查轮廓"/>}
      {(!loaded || error) && <span>{error || (reference ? '正在读取标注结果…' : '正在读取图片…')}</span>}
    </div>
    {mode === 'current' && <figcaption>正在处理
      <small title={item.display_name}>{item.display_name}</small>
    </figcaption>}
  </figure>;
}
