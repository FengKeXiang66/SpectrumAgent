import { useEffect, useMemo, useRef, useState } from 'react';
import { describeError, type CatalogRecord, type DatasetTransport, type Measurement, type MeasurementPreview } from './types';

const choices = {
  imaging: { unknown: '未知', reflection: '反射', transmission: '透射', fluorescence: '荧光', emission: '发射' },
  quantity: { unknown: '未知', dn: 'DN', intensity: '强度', reflectance: '反射率 0–1', percent: '百分反射率',
    transmittance: '透射率', absorbance: '吸光度', radiance: '辐亮度' },
  calibration: { unknown: '未知', uncorrected: '未校正', dark_only: '仅暗校正',
    white_dark: '黑白参考校正', calibrated: '已物理定标' },
  processing: { unknown: '未知', none: '无', processed: '已处理' },
};
const fields = { imaging: '成像方式', quantity: '物理量', calibration: '校正状态', processing: '额外预处理',
  instrument: '仪器', conditions: '测量条件', acquisition_batch: '采集批次' };
const origins = { manual: '项目内人工确认', header: '源头文件声明', unknown: '未声明' };
const keys = Object.keys(fields) as (keyof Measurement)[];

export function describe(values: Measurement) {
  return keys.map(key => {
    const options: Record<string, string> | undefined = choices[key as keyof typeof choices];
    return fields[key] + ' ' + (options?.[values[key]] || values[key] || '未知');
  }).join(' · ');
}

export default function MeasurementDialog({ rows, api, projectId, close, saved }: {
  rows: CatalogRecord[]; api: DatasetTransport; projectId: string; close(): void; saved(count: number, conflicts: number): void;
}) {
  const dialog = useRef<HTMLDialogElement>(null);
  const scope = useMemo(() => ({ project_id: projectId, cube_ids: rows.map(row => row.id) }), [projectId, rows]);
  const [preview, setPreview] = useState<MeasurementPreview>();
  const [draft, setDraft] = useState<Partial<Measurement>>({});
  const [confirmed, setConfirmed] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  useEffect(() => {
    let live = true;
    const element = dialog.current!;
    element.showModal();
    void api.measurements(scope).then(result => {
      if (!live) return;
      const first = result.items[0].measurement.values;
      const common = keys.filter(key => result.items.every(item => item.measurement.values[key] === first[key]));
      setDraft(Object.fromEntries(common.map(key => [key, first[key]])));
      setPreview(result);
    }).catch(reason => { if (live) setError(describeError(reason)); });
    return () => { live = false; element.close(); };
  }, [api, scope]);

  const mixed = keys.filter(key => draft[key] === undefined);
  const update = (key: keyof Measurement, value: string) => {
    setConfirmed(false);
    setDraft(old => ({ ...old, [key]: value }));
  };
  async function save() {
    if (!preview || busy || !confirmed || mixed.length) return;
    setError('');
    setBusy(true);
    try {
      const result = await api.confirmMeasurements(scope, preview.preview, draft as Measurement);
      saved(result.saved, result.conflicts);
    } catch (reason) {
      setError(describeError(reason));
      setBusy(false);
    }
  }
  return <dialog className="dataset-dialog dataset-relink" ref={dialog} aria-labelledby="measurement-title"
    onCancel={event => { event.preventDefault(); if (!busy) close(); }}>
    <h3 id="measurement-title">测量信息 · 当前项目所选 {rows.length} 张图片</h3>
    <p>仅更新下列登记记录。不会修改源文件、转换读数或执行校正。缩放系数来自读取器，不能证明已校正。</p>
    {!preview && !error && <p role="status">正在核对测量信息…</p>}
    {preview && <>
      <ul>{preview.items.map(({ cube_id, measurement, raw, scale_factor, scale_source }, index) =>
        <li key={cube_id}>
          <strong>{rows[index].display_name}</strong> · {origins[measurement.source]}
          {measurement.revision > 0 && `（第 ${measurement.revision} 版）`}
          <div>{raw ? 'DN 原值，未应用缩放' : `原值 ÷ ${scale_factor}`} · scale factor = {scale_factor}
            （{scale_source === 'header' ? '头文件' : '默认值'}）</div>
          <div>{describe(measurement.values)}</div>
          {measurement.header && <details><summary>查看头文件声明</summary>{describe(measurement.header.values)}</details>}
          {!!measurement.conflicts.length && <strong role="alert">暂不能匹配，请核对声明与头文件差异或无效字段（{measurement.conflicts.join('、')}）</strong>}
        </li>)}</ul>
      <p>同批次、同条件的项目参考谱匹配无需填写。跨批次或采集条件比较时，请按实际读数补全信息。DN 或强度仅限同批同条件使用，跨批次和外部标准谱匹配仅支持测量条件兼容的已校正反射率。</p>
      <div className="measurement-fields">
        {keys.map(key => {
          const options = choices[key as keyof typeof choices];
          return <label key={key}>{fields[key]}
            {options ? <select disabled={busy} value={draft[key] ?? ''} onChange={e => update(key, e.target.value)}>
              {draft[key] === undefined && <option disabled value="">多种值，请选择</option>}
              {Object.entries(options).map(([id, text]) => <option key={id} value={id}>{text}</option>)}
            </select> : <input disabled={busy} maxLength={120} value={draft[key] ?? ''}
              placeholder={draft[key] === undefined ? '多种值，请填写或输入“未知”' : '未知'}
              onChange={e => update(key, e.target.value)}/>}
          </label>;
        })}
      </div>
      {!!mixed.length && <p>以下字段不一致，请分别确认或明确填写统一值（{mixed.map(key => fields[key]).join('、')}）。</p>}
      <label><input type="checkbox" disabled={busy || !!mixed.length} checked={confirmed}
        onChange={event => setConfirmed(event.target.checked)}/> 我已核实以上信息适用于所列全部图片。更改后旧推荐需重新核对，头文件冲突会阻止匹配。</label>
    </>}
    {error && <pre role="alert">{error}</pre>}
    <div className="dataset-dialog-actions">
      <button disabled={busy} onClick={close}>关闭</button>
      <button disabled={busy || !confirmed || !!mixed.length} onClick={() => void save()}>
        {busy ? '保存中…' : `确认并保存 ${rows.length} 张`}
      </button>
    </div>
  </dialog>;
}
