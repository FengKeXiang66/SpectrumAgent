import type { SamCandidate } from './types.ts';
import type { EdgeTrimPreferences } from './samEdgeTrim.ts';

type Props = { value: EdgeTrimPreferences; candidate: SamCandidate | null; disabled: boolean;
  onChange(value: EdgeTrimPreferences): void };

export default function SamEdgeTrim({ value, candidate, disabled, onChange }: Props) {
  const trim = candidate?.edge_trim;
  return <section className="annotation-edge-trim" aria-label="SAM 自动去边">
    <label><input type="checkbox" checked={value.enabled} disabled={disabled}
      onChange={event => onChange({ ...value, enabled: event.target.checked })} />自动去边</label>
    <span className="annotation-hint">{value.enabled ? `向内收缩 ${value.radius} 像素` : '保留原始选区'}</span>
    <details><summary>去边设置</summary>
      <label>向内收缩宽度<select aria-label="去边宽度（像素）" value={value.radius} disabled={disabled || !value.enabled}
        onChange={event => onChange({ ...value, radius: Number(event.target.value) })}>
        {Array.from({ length: 10 }, (_, index) => index+1).map(radius => <option key={radius} value={radius}>{radius} 像素</option>)}
      </select></label>
      <p className="annotation-hint">沿原始选区内缩，宽度按原图像素计算；设置保存在本机。关闭可恢复待确认的原始选区。</p>
      <p className="annotation-hint">后续选择“腐蚀后均值”会在当前选区上再次去边。</p>
    </details>
    {trim && trim.radius > 0 && <p role="status">保留 {trim.retained_pixels.toLocaleString()} / {trim.original_pixels.toLocaleString()} 像素。
      白线为原始轮廓，彩色区域为实际标注范围。</p>}
    {candidate?.pixel_count === 0 && <p className="annotation-warning" role="alert">去边后没有可标注像素，请减小宽度或关闭自动去边。</p>}
  </section>;
}
