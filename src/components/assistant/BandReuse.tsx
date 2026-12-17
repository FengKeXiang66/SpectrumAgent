import { useState } from 'react';

export function explicitBandsPrompt(wavelengths: number[], sourceLabel: string) {
  return `请用${sourceLabel}建立训练方案。保留其他预处理，新增固定波段选择或替换已有的波段选择步骤。若已有 SG 或波段聚合，放在其后；若已有 PCA，放在 PCA 前，不额外添加这些算子。仅使用以下波长（nm），容差 1 nm：${JSON.stringify({
    op: 'band_select', method: 'explicit', wavelengths_nm: wavelengths, tolerance_nm: 1,
  })}。先展示方案，待我确认。`;
}

export function BandReuse({waves, label, onUseBands, frozen}: {
  waves: number[]; label: '关键波段' | '差异波段'; onUseBands: (prompt: string) => void; frozen?: number[];
}) {
  const [value, setValue] = useState(String(Math.min(8, waves.length)));
  const n = Number(value);
  const valid = Number.isInteger(n) && n >= 2 && n <= waves.length;
  return <div className="band-reuse">
    {waves.length >= 2 && <>
      <label>取前 <input type="number" min={2} max={waves.length} value={value}
        onChange={event => setValue(event.target.value)}/> 个波段</label>
      <button type="button" className="draft-primary" disabled={!valid}
        onClick={() => onUseBands(explicitBandsPrompt(waves.slice(0, n), `排名前 ${n} 个${label}`))}>
        {valid ? `用前 ${n} 个${label}建方案` : `请输入 2–${waves.length} 的整数`}
      </button>
    </>}
    {frozen && frozen.length >= 2 && <button type="button" disabled={frozen.length > 256}
      title={frozen.length > 256 ? '固定波段选择最多支持 256 个波段' : undefined}
      onClick={() => onUseBands(explicitBandsPrompt(frozen, '冻结入选波段'))}>用冻结入选波段建方案</button>}
  </div>;
}
