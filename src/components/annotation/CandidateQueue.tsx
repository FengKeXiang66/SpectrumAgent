import type { Label, Working } from './types.ts';
import { candidateKey, statistics } from './working.ts';
import { candidateWarnings } from './candidateWarnings.ts';
type Props = { working: Working | null; labels: Label[]; selectedKey: string | null; disabled: boolean;
  onSelect(key: string): void; onSave(): void; canSave: boolean; showCandidates?: boolean };
export default function CandidateQueue({ working, labels, selectedKey, disabled, onSelect, onSave, canSave, showCandidates = true }: Props) {
  const stats = statistics(working);
  return <aside className="annotation-right" aria-label="候选与分布">
    {showCandidates && <section className="annotation-card">
      <h3>候选区域队列 <small>{working?.queue.length ?? '—'}</small></h3>
      <p className="annotation-note">点击物体生成选区，再选择标签确认。SAM 分数表示轮廓预测质量；扩散相似度以种子光谱为参照。</p>
      <div className="annotation-queue" role="list">
        {working?.queue.map((item, index) => {
          const key = candidateKey(item);
          return <button type="button" role="listitem" key={`${key}:${index}`} disabled={disabled} aria-pressed={selectedKey === key}
            className={selectedKey === key ? 'selected' : ''} onClick={() => onSelect(key)}>
            <b>候选 {index + 1} · {item.pixel_count.toLocaleString()} px</b>
            {item.method === 'sam' ? <><span>SAM 原轮廓预测质量 {item.predicted_iou.toFixed(3)}</span><small>{item.model_name} · 备选轮廓</small>
              {!!item.edge_trim?.radius && <small>去边 {item.edge_trim.radius} 像素 · 原选区 {item.edge_trim.original_pixels.toLocaleString()} px</small>}
              {item.image_fraction != null && <small>覆盖全图 {(item.image_fraction * 100).toFixed(1)}%</small>}
              {candidateWarnings(item).map(warning => <small className="annotation-note" key={warning}>{warning}</small>)}
            </> : <><span>最小 {item.min_similarity.toFixed(4)} · 平均 {item.avg_similarity.toFixed(4)}</span>
            <small>{item.superpixels.length} 个超像素 · #{item.superpixels.slice(0, 3).join(' / ')}{item.superpixels.length > 3 ? ' …' : ''}</small></>}
          </button>;
        })}
        {!!working && !working.queue.length && <p className="annotation-hint">队列为空。点选或绘制提示以生成候选。</p>}
      </div>
      {working?.queue.some(item => item.method !== 'sam') && <p className="annotation-hint">光谱扩散默认入队下限 0.60，可调；沿链增长的相似度可能低于扩散阈值。</p>}
    </section>}
    <section className="annotation-card">
      <h3>已标注像素分布</h3>
      <ul className="annotation-distribution">
        {labels.map((label, index) => <li key={label.id}><span><i className="annotation-swatch" style={{ backgroundColor: label.color_hex }} />{label.code}</span><b>{stats ? (stats.label_counts[String(index)] ?? 0).toLocaleString() : '—'} px</b></li>)}
        <li><span>不确定（-2）</span><b>{stats?.uncertain_pixels.toLocaleString() ?? '—'} px</b></li>
        <li><span>留白（-1）</span><b>{stats?.blank_pixels.toLocaleString() ?? '—'} px</b></li>
      </ul>
      <button className="annotation-primary" disabled={disabled || !canSave} onClick={onSave}>保存并聚合</button>
      <p className="annotation-hint">{canSave ? '保存当前标注与 JSON 文件；备注和校验见「保存与校验」。'
        : '本图尚无已标注像素，请先确认至少一个标签；仅浏览时可点「下一张 →」直接切换。'}</p>
    </section>
  </aside>;
}
