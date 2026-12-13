import { useState } from 'react';
import { invoke } from '@tauri-apps/api/core';

export type SmokeMetrics = { nan_ratio: number; reflectance_range: [number, number]; bands: number; shape: [number, number, number]; elapsed_ms: number };

export default function SmokePanel() {
  const [error, setError] = useState('');
  const [busy, setBusy] = useState(false);
  const [metrics, setMetrics] = useState<SmokeMetrics | null>(null);
  const run = async () => {
    if (busy) return;
    setBusy(true); setMetrics(null); setError('');
    try {
      setMetrics(await invoke<SmokeMetrics>('run_smoke'));
    } catch {
      setError('本机自检未完成，请检查引擎状态与日志。');
    } finally { setBusy(false); }
  };
  return <section aria-label="本机光谱自检">
    <p>读取内置 ENVI 示例并执行 SNV 标准化，用于确认本机引擎可用。</p>
    <button type="button" onClick={() => void run()} disabled={busy}>{busy ? '正在读取并处理…' : '运行本机光谱自检'}</button>
    {error && <p role="alert">{error}</p>}
    {metrics && <div role="status">
      <p>自检完成，耗时 {metrics.elapsed_ms.toFixed(0)} 毫秒。</p>
      <dl>
        <div><dt>图像尺寸（行 × 列）</dt><dd>{metrics.shape[0]} × {metrics.shape[1]}</dd></div>
        <div><dt>波段数</dt><dd>{metrics.bands}</dd></div>
        <div><dt>缺失值比例</dt><dd>{(100 * metrics.nan_ratio).toFixed(2)}%</dd></div>
        <div><dt>SNV 后数值范围</dt><dd>{metrics.reflectance_range.map(value => value.toFixed(3)).join(' 至 ')}</dd></div>
      </dl>
    </div>}
  </section>;
}
