import type { ReferenceMatch, SkippedReference } from './auto-api.ts';

export function AcquisitionScope({checked, onChange, disabled}: {
  checked:boolean; onChange(value:boolean):void; disabled?:boolean;
}) {
  return <>
    <label><input type="checkbox" checked={checked} disabled={disabled}
      onChange={e=>onChange(e.target.checked)}/> 跨批次或采集条件比较</label>
    <p className="annotation-hint">{checked
      ? '请在数据集列表补全所选图片的“测量信息”。仅支持成像方式、仪器和测量条件一致的已校正反射率。'
      : '默认同批次、同条件，无需填写测量信息。若采集方式、条件或批次不同，请勾选。已知冲突会自动检查。'}</p>
  </>;
}

export function SkippedReferences({rows}: {rows?:SkippedReference[]}) {
  if (!rows?.length) return null;
  return <details className="annotation-warning" open={rows.length <= 3}>
    <summary>已跳过 {rows.length} 条不合格参考，查看原因</summary>
    {rows.map(r=><p key={r.key}>{r.name} · {r.image} / {r.region_id} · 有效 {r.valid}/{r.pixels} 像素 · {r.reason}</p>)}
  </details>;
}

export function ReferenceLimits({params, directory, total}: Pick<ReferenceMatch,'params'> & {directory?:boolean; total?:number}) {
  return <>
    <p>{params.algorithm} · 留组核对 {params.comparisons}{total!=null && ' / '+total} 条
      {params.max_angle!=null && <> · {params.rule==='manual_angle'?'手动角度上限':directory?'参考校准角度':'校准角度上限'} {params.max_angle.toFixed(3)}°</>}
      {!directory && params.min_gap!=null && <> · 最小类别差 {params.min_gap.toFixed(3)}°</>}
    </p>
    {params.reason && <p className={directory?'annotation-hint':'annotation-warning'}>{directory
      ? '光谱未能独立校准，单目标赋类以目录为准。' : params.reason}</p>}
  </>;
}

export function ReferencePixels({match,valid}: {match:ReferenceMatch;valid?:number}) {
  return <>
    {match.spread!=null && <p>方向离散度 {match.spread.toFixed(4)}</p>}
    {match.supported!=null && <p>逐像素支持率 {match.supported} / {valid}
      {match.support_fraction!=null && <> · {(100*match.support_fraction).toFixed(2)}%</>}
      （有效像素中最近类别与区域一致且未超出角度上限）</p>}
  </>;
}
