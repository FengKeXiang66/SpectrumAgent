import { useState } from 'react';
import type { ApplyExplicitBandsAction, SendAction } from './ui-actions';

export function bandAction(waves: number[], source: NonNullable<ApplyExplicitBandsAction['source_label']>,
                           experimentId?: string): ApplyExplicitBandsAction {
  return {kind:'apply_explicit_bands', wavelengths_nm:waves, tolerance_nm:1, source_label:source,
    ...(experimentId ? {source_experiment_id:experimentId} : {})};
}

export function BandReuse({waves, onAction, experimentId, frozen, disabled}: {
  waves: number[]; onAction: SendAction; experimentId?: string; frozen?: number[]; disabled?: boolean;
}) {
  const label = experimentId ? '关键波段' : '差异波段';
  const [value, setValue] = useState(String(Math.min(8, waves.length)));
  const n = Number(value);
  const valid = Number.isInteger(n) && n >= 2 && n <= waves.length;
  return <div className="band-reuse">
    {waves.length >= 2 && <>
      <label>取前 <input disabled={disabled} type="number" min={2} max={waves.length} value={value}
        onChange={event => setValue(event.target.value)}/> 个波段</label>
      <button type="button" className="draft-primary" disabled={disabled || !valid}
        onClick={() => onAction(bandAction(waves.slice(0, n), experimentId ? 'key_bands' : 'diff_bands', experimentId))}>
        {valid ? `用前 ${n} 个${label}建方案` : `请输入 2–${waves.length} 的整数`}
      </button>
    </>}
    {frozen && frozen.length >= 2 && <button type="button" disabled={disabled || frozen.length > 256}
      title={frozen.length > 256 ? '固定波段选择最多支持 256 个波段' : undefined}
      onClick={() => onAction(bandAction(frozen, 'frozen_bands', experimentId))}>用冻结入选波段建方案</button>}
  </div>;
}
