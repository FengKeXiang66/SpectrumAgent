import { useEffect, useMemo, useRef, useState, type ReactNode } from 'react';
import BandRecommendation, { useBandRecommendation } from './BandRecommendation.tsx';
import { BandTransfer } from './SchemePicker.tsx';
import type { BandOrigin } from './types.ts';
import { describeAnnotationError, type AnnotationApi, type BandInfo, type BandPreview, type BandRequest, type LabelSchema, type Pixel } from './types.ts';

const defaults = { manual: false, threshold: '', dark: false, area: '1', fill: false, picks: [] as Pixel[] };
type Settings = typeof defaults;

export function useBandSelection(api: AnnotationApi, id: string, project: string | undefined,
  revision: number | null, active: boolean, initialBand: number, palette: LabelSchema[]) {
  const [info, setInfo] = useState<BandInfo>();
  const [problem, setProblem] = useState('');
  const [band, setBand] = useState(initialBand);
  const [settings, setSettings] = useState(defaults);
  const [origins, setOrigins] = useState<BandOrigin[]>([]);
  const [attempt, setAttempt] = useState(0);
  const [result, setResult] = useState<{ request: BandRequest; preview?: BandPreview; error?: string }>();
  const [range, setRange] = useState<{ band: number; low: number; high: number }>();
  const queue = useRef(Promise.resolve());

  useEffect(() => {
    setInfo(undefined); setProblem(''); setResult(undefined); setRange(undefined);
    setSettings(defaults); setOrigins([]);
    if (!active || !project) return;
    let cancelled = false;
    void api.bandInfo(id, project).then(next => {
      if (cancelled) return;
      setBand(next.indices.includes(initialBand) ? initialBand : next.indices[0]);
      setInfo(next);
    }).catch(error => { if (!cancelled) setProblem(describeAnnotationError(error)); });
    return () => { cancelled = true; };
  }, [api, id, project, active, initialBand, attempt]);

  const area = Number(settings.area);
  const value = Number(settings.threshold);
  const invalid = !Number.isInteger(area) || area < 1 || area > 2147483647 ? '最小面积须为正整数'
    : settings.manual && (!settings.threshold.trim() || !Number.isFinite(value)) ? '请输入有限的阈值' : '';
  // Identity is deliberately per edit, even for a rapid A → B → A sequence.
  const request = useMemo<BandRequest | undefined>(() => {
    if (!active || !info || !project || revision === null || invalid) return;
    return { project_id: project, revision, configuration: info.configuration, origins,
      params: { band, min_area: area, threshold: settings.manual ? value : null,
        polarity: settings.dark ? 'dark' : 'bright', fill: settings.fill, picks: settings.picks } };
  }, [active, info, project, revision, invalid, band, area, value, settings, palette, id, origins]);

  const recommendation = useBandRecommendation(api, id, project, info, request, preset => {
    const { params } = preset;
    setBand(params.band); setOrigins(preset.origins);
    setSettings({ dark: params.polarity === 'dark', area: String(params.min_area), fill: params.fill,
      manual: params.threshold !== null, threshold: String(params.threshold ?? ''), picks: [] });
  });

  useEffect(() => {
    if (!request) return;
    let cancelled = false;
    const timer = window.setTimeout(() => {
      // Keep at most one in flight. Superseded queued slider positions skip IPC.
      queue.current = queue.current.then(async () => {
        if (cancelled) return;
        try {
          const preview = await api.bandPreview(id, request);
          if (!cancelled) {
            setResult({ request, preview });
            setRange({ band, low: preview.low, high: preview.high });
          }
        } catch (error) {
          if (!cancelled) setResult({ request, error: describeAnnotationError(error) });
        }
      });
    }, settings.picks.length ? 30 : 160);
    return () => { cancelled = true; window.clearTimeout(timer); };
  }, [api, id, request, band, settings.picks]);

  const current = request && result?.request === request ? result : undefined;
  const preview = current?.preview;
  const update = (change: Partial<Settings>) => setSettings(old => ({ ...old, picks: [], ...change }));
  return { id, info, band, request, preview, settings, update, recommendation,
    range: range?.band === band ? range : undefined,
    error: problem || invalid || current?.error,
    retry: () => setAttempt(n => n + 1),
    changeBand: (index: number) => { setBand(index); setOrigins([]); update({}); },
    pick: (point: Pixel) => {
      if (preview && settings.picks.length < 512) update({ picks: [...settings.picks, point] });
    },
  };
}

type Props = {
  selection: ReturnType<typeof useBandSelection>; wavelengths: number[]; disabled: boolean;
  reviewed: boolean; canApply: boolean; cancel(): void; apply(): void; children: ReactNode;
};

export default function BandSelection({ selection, wavelengths, disabled, reviewed, canApply, cancel, apply, children }: Props) {
  const { band, info, preview, range, settings, error, update, changeBand } = selection;
  const position = info?.indices.indexOf(band) ?? -1;
  const options = useMemo(() => info?.indices.map(i =>
    <option key={i} value={i}>#{i}{wavelengths[i] == null ? '' :
      ' · ' + wavelengths[i] + ' ' + (info.unit === 'um' ? 'μm' : info.unit ?? '（单位未知）')}</option>),
  [info, wavelengths]);
  const hint = !preview ? '' : !preview.components ? '阈值或最小面积过滤后没有目标'
    : !preview.pixels ? '未保留目标，可继续点选或恢复全部'
    : !preview.available ? '全部与已有标注重叠，没有可写入的像素'
    : preview.pixels === preview.valid ? '已选中所有有效像素，请核对阈值和极性' : '';
  return <div className="aw-band">
    {info && <fieldset disabled={disabled}>
      <BandRecommendation state={selection.recommendation} info={info} wavelengths={wavelengths} reviewed={reviewed}/>
      {selection.request && preview && <BandTransfer id={selection.id} project={selection.request.project_id}
        request={selection.request} info={info} runs={selection.recommendation.runs}/>}
      <label>原始波段（从 0 起）
        <select value={band} onChange={e => changeBand(Number(e.target.value))}>
          {options}
        </select>
      </label>
      <input type="range" aria-label="有效波段位置" min={0} max={info.indices.length - 1} value={position}
        onChange={e => changeBand(info.indices[Number(e.target.value)])}/>
      <small>有效波段 {position + 1} / {info.indices.length} · 配置 v{info.revision} · {info.reading}</small>
      <div className="aw-band-row">
        <label>阈值方式<select value={settings.manual ? 'manual' : 'otsu'}
          onChange={e => update({ manual: e.target.value === 'manual', threshold: preview ? String(preview.threshold) : settings.threshold })}>
          <option value="otsu">Otsu 自动</option><option value="manual">手动</option>
        </select></label>
        <label>目标<select value={settings.dark ? 'dark' : 'bright'} onChange={e => update({ dark: e.target.value === 'dark' })}>
          <option value="bright">亮 · ＞阈值</option><option value="dark">暗 · ≤阈值</option>
        </select></label>
      </div>
      {settings.manual && <>
        <label>阈值<input type="number" step="any" value={settings.threshold} onChange={e => update({ threshold: e.target.value })}/></label>
        {range && <input type="range" aria-label="调整阈值" min={range.low} max={range.high} step="any"
          value={settings.threshold || range.low} onChange={e => update({ threshold: e.target.value })}/>}
      </>}
      <div className="aw-band-row">
        <label>最小面积（px）<input type="number" min={1} step={1} value={settings.area}
          onChange={e => update({ area: e.target.value })}/></label>
        <label><input type="checkbox" checked={settings.fill} onChange={e => update({ fill: e.target.checked })}/> 填充孔洞</label>
      </div>
      <small>{selection.recommendation.brush ? '采样中。切回点选连通域或点击推荐项查看掩码。'
        : '默认保留全部。单击目标单独保留，继续点击可增减目标。调整参数会重置点选。'}</small>
      {!!settings.picks.length && <button onClick={() => update({})}>恢复全部目标</button>}
    </fieldset>}
    {error ? <div role="alert" className="annotation-warning">{error}
      <button disabled={disabled} onClick={selection.retry}>重新载入</button></div>
      : !preview ? <div className="aw-band-summary" role="status">正在核对图片并生成预览…</div>
      : <div role="status" className="aw-band-summary">
        <div>阈值 {preview.threshold} · 有效像素 {preview.valid}</div>
        <div>保留 {preview.kept} / {preview.components} 个目标 · {preview.pixels} px</div>
        <strong>青色可写 {preview.available} px</strong> · 橙色重叠 {preview.overlap} px
        <div>蓝色未选中 · 保护已有标注及不确定区域</div>
        {preview.missed && <div>点击处没有符合条件的目标</div>}
        {settings.picks.length >= 512 && <div>点选已达上限，请恢复全部后重选</div>}
        {hint && <div className="annotation-warning">{hint}</div>}
      </div>}
    <small>选择项目标签后应用，仅写入草稿。</small>
    {children}
    <div className="annotation-actions">
      <button className="annotation-primary" disabled={disabled || !canApply} onClick={apply}>应用选区到草稿</button>
      <button disabled={disabled} onClick={cancel}>取消选区</button>
    </div>
  </div>;
}
