import { useEffect, useMemo, useRef, useState } from 'react';
import { describe } from './MeasurementDialog';
import { describeError, type BandPreview, type BandReport, type CatalogRecord, type DatasetTransport } from './types';

const pageSize = 80;
const percent = (v: number | null) => v === null ? '—' : (100 * v).toFixed(2) + '%';
const signal = (v: number) => String(Number(v.toPrecision(6)));

export default function BandQualityDialog({ rows, api, projectId, close, saved }: {
  rows: CatalogRecord[]; api: DatasetTransport; projectId: string; close(): void; saved(changed: number): void;
}) {
  const dialog = useRef<HTMLDialogElement>(null);
  const sequence = useRef(0);
  const scope = useMemo(() => ({ project_id: projectId, cube_ids: rows.map(row => row.id) }), [projectId, rows]);
  const [preview, setPreview] = useState<BandPreview>();
  const [index, setIndex] = useState(0);
  const [report, setReport] = useState<BandReport>();
  const [scanning, setScanning] = useState(false);
  const [saving, setSaving] = useState(false);
  const [confirmed, setConfirmed] = useState(false);
  const [draft, setDraft] = useState(new Set<number>());
  const [start, setStart] = useState(1);
  const [end, setEnd] = useState(1);
  const [error, setError] = useState('');
  const [suspects, setSuspects] = useState(false);
  const [page, setPage] = useState(0);

  useEffect(() => {
    const element = dialog.current!;
    element.showModal();
    const id = ++sequence.current;
    void api.bandPreview(scope).then(result => {
      if (id !== sequence.current) return;
      setPreview(result);
      setDraft(new Set(result.items[0].indices));
      setEnd(result.count);
    }).catch(reason => { if (id === sequence.current) setError(describeError(reason)); });
    return () => { sequence.current++; element.close(); };
  }, [api, scope]);

  const current = preview?.items[index];
  const active = new Set(current?.indices);
  const all = Array.from({ length: preview?.count ?? 0 }, (_, i) => i);
  const suggested = all.filter(i => report?.bands[i].reasons.length);
  const visible = suspects ? suggested : all;
  const mixed = useMemo(() => {
    if (!preview) return false;
    const first = preview.items[0].indices;
    return preview.items.some(item => item.indices.length !== first.length || item.indices.some((n, i) => first[i] !== n));
  }, [preview]);
  const rangeValid = Number.isInteger(start) && Number.isInteger(end) && start >= 1 && end <= all.length && start <= end;

  function edit(next: Set<number>) {
    setDraft(next);
    setConfirmed(false);
  }
  function discardScan() {
    sequence.current++;
    setScanning(false);
    setSuspects(false);
    setReport(undefined);
    setPage(0);
    setError('');
    setConfirmed(false);
  }
  async function scan() {
    if (!preview || !current) return;
    discardScan();
    const id = sequence.current;
    setScanning(true);
    try {
      const result = await api.diagnoseBands(scope, preview.preview, current.cube_id);
      if (id === sequence.current) setReport(result);
    } catch (reason) {
      if (id === sequence.current) setError(describeError(reason));
    } finally {
      if (id === sequence.current) setScanning(false);
    }
  }
  async function save() {
    if (!preview || saving || scanning || !confirmed || draft.size < 3) return;
    setSaving(true);
    setError('');
    const id = ++sequence.current;
    try {
      const result = await api.saveBands(scope, preview.preview, all.filter(i => draft.has(i)));
      if (id === sequence.current) saved(result.changed);
    } catch (reason) {
      if (id === sequence.current) {
        setSaving(false);
        setConfirmed(false);
        setError(describeError(reason));
      }
    }
  }

  return <dialog className="dataset-dialog dataset-relink band-quality" ref={dialog} aria-labelledby="band-title"
    onCancel={event => { event.preventDefault(); if (!saving) close(); }}>
    <h3 id="band-title">波段质量 · 当前项目所选 {rows.length} 张图片</h3>
    {!preview && !error && <p role="status">正在核对波长轴和已保存配置…</p>}
    {preview && current && <>
      {(!preview.unit || !preview.wavelengths.length) && <p role="alert">
        {preview.axis_issue || '缺少可核实的波长或单位'}。可按原编号诊断，暂不能进行参考谱匹配。
      </p>}
      <div className="dataset-toolbar">
        <label>查看图片 <select disabled={saving} value={index} onChange={e => {
          discardScan();
          setIndex(Number(e.target.value));
        }}>{rows.map((row, i) => <option key={row.id} value={i}>{row.display_name} · {preview.items[i].revision
          ? '第 ' + preview.items[i].revision + ' 版' : '默认'} · 保留 {preview.items[i].indices.length}/{preview.count}</option>)}</select></label>
        {scanning ? <button onClick={discardScan}>取消等待</button>
          : <button disabled={saving} onClick={() => void scan()}>诊断此图</button>}
        {scanning && <span role="status">分块统计中，取消或切图将丢弃结果…</span>}
      </div>
      {rows.length > 1 && <details>
        <summary>核对保存范围 · 以下 {rows.length} 张图片将使用同一份草稿，切图仅切换已保存值和诊断</summary>
        <ul>{rows.map((r, i) => <li key={r.id}>{r.display_name} · {preview.items[i].revision
          ? '第 ' + preview.items[i].revision + ' 版' : '默认全部'} · 保留 {preview.items[i].indices.length} 个波段</li>)}</ul>
      </details>}
      {mixed && <p role="alert">已保存设置不同。草稿初始取自 {rows[0].display_name}，保存会覆盖所选图片的不同设置。</p>}
      {report && <div className="band-notes">
        <p>{describe(report.measurement.values)} · {report.raw ? '原始 DN' : '原值 ÷ ' + report.scale}</p>
        {!!report.measurement.conflicts.length && <p role="alert">测量声明冲突，暂停物理范围判断及匹配。{report.measurement.conflicts.join('、')}</p>}
        <p>比例按全图 {report.total} 个像素统计。无效含非有限值
          {report.ignore !== null && '、声明无效值 ' + report.ignore}
          {report.ceiling !== null && '、超出 0–' + report.ceiling + ' 的读数'}
          {report.saturation === null ? '。缺少可核实的原始饱和阈值，无法判断饱和。' : '、达到饱和阈值 ' + report.saturation + ' 的读数。'}
          零值单独统计。</p>
        <p>分位数沿整图逐行等距取 {report.sampled} 个位置，逐波段剔除无效值。邻差为中位数与两邻带中位数均值之差的绝对值，除以三者最大绝对值。— 表示缺少依据。</p>
      </div>}
      <fieldset disabled={saving}>
        <legend>有效波段草稿 · 保留 {draft.size} / {preview.count}</legend>
        <div className="dataset-toolbar">
          <label>起始编号 <input type="number" min={1} max={preview.count} value={start || ''} onChange={e => setStart(Number(e.target.value))}/></label>
          <label>结束编号 <input type="number" min={1} max={preview.count} value={end || ''} onChange={e => setEnd(Number(e.target.value))}/></label>
          <button disabled={!rangeValid} onClick={() => edit(new Set(all.slice(start-1, end)))}>仅保留范围</button>
          <button disabled={!rangeValid} onClick={() => edit(new Set([...draft].filter(i => i < start-1 || i >= end)))}>排除范围</button>
          <button onClick={() => edit(new Set(all))}>恢复全部</button>
          <button onClick={() => edit(active)}>载入此图已保存值</button>
        </div>
        {report && <div className="dataset-toolbar">
          <strong>建议复核 {suggested.length} 个波段</strong>
          <label><input type="checkbox" checked={suspects} onChange={e => { setPage(0); setSuspects(e.target.checked); }}/>只看建议</label>
          <button disabled={!suggested.length} onClick={() => edit(new Set([...draft].filter(i => !report.bands[i].reasons.length)))}>
            从草稿排除此图建议项</button>
        </div>}
        <div className="band-table" key={page + '-' + suspects}>
          <table><thead><tr><th>保留</th><th>已保存</th><th>原编号</th><th>波长 {preview.unit ?? '单位未知'}</th>
            {report && <><th>有限</th><th>零值</th><th>无效</th><th>饱和</th><th>P5 / P50 / P95</th><th>邻差</th><th>建议原因</th></>}</tr></thead>
            <tbody>{visible.slice(page*pageSize, (page+1)*pageSize).map(i => {
              const stat = report?.bands[i];
              return <tr key={i} className={stat?.reasons.length ? 'band-suspect' : undefined}>
                <td><input aria-label={'保留波段 ' + (i+1)} type="checkbox" checked={draft.has(i)} onChange={e => {
                  const next = new Set(draft);
                  if (e.target.checked) next.add(i); else next.delete(i);
                  edit(next);
                }}/></td>
                <td>{active.has(i) ? '保留' : '排除'}</td><td>{i+1}</td><td>{preview.wavelengths[i] ?? '—'}</td>
                {stat && <><td>{percent(stat.finite)}</td><td>{percent(stat.zero)}</td><td>{percent(stat.invalid)}</td>
                  <td>{percent(stat.saturated)}</td><td>{stat.quantiles?.map(signal).join(' / ') ?? '—'}</td>
                  <td>{percent(stat.deviation)}</td><td>{stat.reasons.join('，')}</td></>}
              </tr>;
            })}</tbody>
          </table>
        </div>
        {visible.length > pageSize && <div className="dataset-pagination">
          <button disabled={!page} onClick={() => setPage(page-1)}>上一页</button>
          {page+1} / {Math.ceil(visible.length/pageSize)}
          <button disabled={(page+1)*pageSize >= visible.length} onClick={() => setPage(page+1)}>下一页</button>
        </div>}
      </fieldset>
      {draft.size < 3 && <p role="alert">有效波段不足，至少保留 3 个波段才能保存。</p>}
      <label><input type="checkbox" checked={confirmed} disabled={saving || scanning || draft.size < 3}
        onChange={e => setConfirmed(e.target.checked)}/>确认将这 {draft.size} 个波段用于所选 {rows.length} 张图片的光谱辅助标注和评估。变更后需重新冻结推荐。</label>
    </>}
    {error && <p role="alert">{error}</p>}
    <div className="dataset-dialog-actions">
      <button disabled={saving} onClick={close}>取消</button>
      <button disabled={!confirmed || scanning || saving || draft.size < 3} onClick={() => void save()}>
        {saving ? '核对源文件并保存中…' : '保存有效波段'}</button>
    </div>
  </dialog>;
}
