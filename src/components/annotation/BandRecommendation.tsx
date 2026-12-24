import { useLayoutEffect, useRef, useState } from 'react';
import { mergeStroke, type BandBrush, type BrushMode } from './canvas/bandBrush.ts';
import { describeAnnotationError, type AnnotationApi, type BandInfo, type BandOrigin, type BandParameters,
  type BandRanking, type BandRequest, type Representative, type SampleRun } from './types.ts';

type Preset = { params: Omit<BandParameters, 'picks'>; origins: BandOrigin[]; reading: string };
type Memory = { project: string; representatives: Representative[]; preset?: Preset };
// Session-only, one project at a time. Workbench remounts on image navigation.
let retained: Memory | undefined;
const origin = ({ cube_id, configuration }: BandOrigin): BandOrigin => ({ cube_id, configuration });

export function useBandRecommendation(api: AnnotationApi, id: string, project: string | undefined,
  info: BandInfo | undefined, request: BandRequest | undefined, load: (preset: Preset) => void) {
  const [open, setOpen] = useState(false);
  const [mode, setMode] = useState<BrushMode | 'pick'>('pick');
  const [radius, setRadius] = useState(4);
  const [history, setHistory] = useState<SampleRun[][]>([[]]);
  // Undo restores pixels but must never restore an earlier grant.
  const [generation, setGeneration] = useState(() => crypto.randomUUID());
  const runs = history[history.length-1];
  const [ranking, setRanking] = useState<BandRanking>();
  const [memory, setMemory] = useState<Memory>();
  const [confirmed, setConfirmed] = useState(false);
  const [pending, setPending] = useState(false);
  const [error, setError] = useState('');
  const serial = useRef(0);
  const queue = useRef(Promise.resolve());
  const activeRequest = useRef(request);
  useLayoutEffect(() => { activeRequest.current = request; }, [request]);

  function invalidate() {
    serial.current++;
    setRanking(undefined); setError(''); setPending(false);
  }
  useLayoutEffect(() => {
    invalidate();
    setGeneration(crypto.randomUUID());
    setMode('pick'); setOpen(false); setHistory([[]]); setConfirmed(false);
    if (project && retained?.project !== project) retained = undefined;
    setMemory(project ? retained ?? { project, representatives: [] } : undefined);
    return () => { serial.current++; };
  }, [project, id, info]);

  const reps = memory?.representatives ?? [];
  const preset = memory?.preset;
  const currentRep = reps.find(ref => ref.cube_id === id);
  const target = runs.reduce((n, run) => n+Math.max(0, run[2]), 0);
  const background = runs.reduce((n, run) => n+Math.max(0, -run[2]), 0);
  const undo = () => {
    if (history.length > 1) { invalidate(); setGeneration(crypto.randomUUID()); setHistory(history.slice(0, -1)); }
  };
  const push = (next: SampleRun[]) => {
    invalidate();
    setGeneration(crypto.randomUUID());
    setHistory(old => [...old.slice(-20), next]);
  };
  const brush: BandBrush | undefined = mode === 'pick' ? undefined : {
    mode, radius, runs, begin: invalidate,
    commit: stroke => {
      try { push(mergeStroke(runs, stroke)); }
      catch (failure) { setError(describeAnnotationError(failure)); }
    },
  };

  function remember(changes: Partial<Memory>) {
    if (!memory) return;
    retained = { ...memory, ...changes };
    setMemory(retained); setConfirmed(false); setError('');
  }
  function keepStatistics() {
    if (!ranking?.token || !info) return;
    const ref = { cube_id: id, configuration: info.configuration, token: ranking.token };
    remember({ representatives: [...reps.filter(item => item.cube_id !== id), ref] });
  }
  function keepParameters() {
    if (!request || !info) return;
    const { band, fill, min_area, polarity, threshold } = request.params;
    // A new calibration binds the reviewed image and any supporting representatives.
    const origins = request.origins?.filter(ref => ref.cube_id !== id) ?? [];
    origins.unshift({ cube_id: id, configuration: info.configuration });
    if (origins.length > 6) {
      setError('已达到 6 张来源图片的上限，请直接复用已保留的参数，或在本图重新选波段。');
      return;
    }
    remember({ preset: { params: { band, fill, min_area, polarity, threshold }, reading: info.reading,
      origins } });
  }
  function analyze(compare: boolean) {
    if (!info || !project || pending || (compare && !confirmed)) return;
    invalidate();
    if (!compare && Math.min(target, background) < 4) {
      setError('请在目标与背景各涂至少 4 个不同像素。'); return;
    }
    const ticket = serial.current;
    setPending(true);
    const context = { project_id: project, configuration: info.configuration };
    queue.current = queue.current.then(async () => {
      if (serial.current !== ticket) return;
      try {
        const result = await api.bandAnalysis(id, compare
          ? { ...context, action: 'compare', representatives: reps }
          : { ...context, action: 'recommend', runs, retained: reps.map(ref => ref.token) });
        if (serial.current === ticket) setRanking(result);
      } catch (failure) {
        if (serial.current === ticket) setError(describeAnnotationError(failure));
      } finally {
        if (serial.current === ticket) setPending(false);
      }
    });
  }
  async function reuse() {
    if (!preset || !project || !info || pending || !confirmed) return;
    const ticket = ++serial.current;
    setPending(true); setError('');
    try {
      const result = await api.bandReuse(id, { project_id: project, configuration: info.configuration,
        band: preset.params.band, origins: preset.origins });
      if (ticket !== serial.current || !result.compatible || activeRequest.current !== request) return;
      setMode('pick'); load(preset); setConfirmed(false);
    } catch (failure) {
      if (serial.current === ticket) setError(describeAnnotationError(failure));
    } finally {
      if (serial.current === ticket) setPending(false);
    }
  }
  function choose(item: BandRanking['candidates'][number]) {
    if (!info || !ranking) return;
    setMode('pick'); setError('');
    load({ reading: info.reading, origins: ranking.images > 1 ? reps.map(origin) : [],
      params: { band: item.band, polarity: item.polarity, threshold: null,
        min_area: request?.params.min_area ?? 1, fill: request?.params.fill ?? false } });
  }
  return { open, mode, setMode, radius, setRadius, brush, target, background, undo, canUndo: history.length > 1,
    params: request?.params, runs, generation,
    clear: () => push([]), toggle: () => {
      if (pending) invalidate();
      setOpen(!open); setMode('pick');
    },
    analyze, pending, error, ranking, choose, reps, currentRep, preset, keepStatistics, keepParameters,
    forget: () => { invalidate(); remember({ representatives: [], preset: undefined }); },
    reuse, confirmed, setConfirmed };
}

const modes = [['target', '目标'], ['background', '背景'], ['erase', '擦除'], ['pick', '点选连通域']] as const;
const countRange = ([low, high]: [number, number]) => low === high ? String(low) : low+'–'+high;

export default function BandRecommendation({ state: s, info, wavelengths, reviewed }: {
  state: ReturnType<typeof useBandRecommendation>; info: BandInfo; wavelengths: number[]; reviewed: boolean;
}) {
  const rank = s.ranking;
  const multi = !!rank && rank.images > 1;
  const saved = s.preset?.params;
  return <div className="aw-recommend">
    <button aria-expanded={s.open} onClick={s.toggle}>推荐波段 {s.open ? '▴' : '▾'}
      {!!s.reps.length && ' · 代表图 '+s.reps.length}{saved && ' · 已留 #'+saved.band}</button>
    {s.open && <>
      <div className="aw-modes">{modes.map(([key, name]) =>
        <button key={key} data-mode={key} aria-pressed={s.mode === key} onClick={() => s.setMode(key)}>{name}</button>)}</div>
      {s.brush && <label>笔刷直径 {2*s.radius+1} px
        <input type="range" min={0} max={20} value={s.radius} onChange={e => s.setRadius(Number(e.target.value))}/>
      </label>}
      <small>临时像素 · 目标 {s.target} / 背景 {s.background} · 重叠以后画为准</small>
      <small>{Math.min(s.target,s.background)<4
        ? '目标和背景各涂至少 4 个不同像素，再在对话栏请求推荐。'
        : '抬笔后可直接问「按笔画比较波段和阈值」。手动分析选用全图 Otsu。'}</small>
      <div className="annotation-actions">
        <button disabled={!s.canUndo} onClick={s.undo}>撤销笔画</button>
        <button disabled={!s.target && !s.background} onClick={s.clear}>清空笔画</button>
        <button className="annotation-primary" disabled={s.pending} onClick={() => void s.analyze(false)}>分析本图</button>
      </div>
      {s.pending && <small role="status">正在核对来源与统计…</small>}
      {s.error && <small role="alert" className="annotation-warning">{s.error}</small>}
      {rank && <>
        <small>{multi ? rank.images+' 张代表图等权 · 有效数与邻带取最少值' : '仅依据本图'} · 可分性分数非准确率</small>
        {rank.valid_range && <small>逐波段有效像素 · 目标 {countRange(rank.valid_range.target)} / 背景 {countRange(rank.valid_range.background)}</small>}
        {rank.candidates.length < 3 && <small>可靠候选不足，可补画或手选。</small>}
        {rank.candidates.map(item => <button key={item.band} className="aw-band-choice" disabled={s.pending}
          aria-current={s.params?.band === item.band && s.params.polarity === item.polarity}
          onClick={() => s.choose(item)}>
          <strong>#{item.band} {wavelengths[item.band] != null && wavelengths[item.band]+' '+(info.unit === 'um' ? 'μm' : info.unit ?? '（单位未知）')}
            {' · 目标'}{item.polarity === 'bright' ? '亮' : '暗'} · {item.score} 分</strong>
          <small>有效目标 {item.target} / 背景 {item.background} · 差异比 {item.contrast} · 同向邻带 {item.neighbors}
            {multi && ' · 跨图最小/最大分 '+item.stability}</small>
        </button>)}
        <details open={!rank.candidates.length}><summary>评分依据与质量提示</summary>
          <small>差异比为中位数差绝对值除以两组 MAD 之和加稳定项。按样本量、有效率、信号和邻带一致性加权。
            {multi && '跨图只保留方向一致的共同波段，差异比取中位数，评分按各图调和平均并对波动降权。'}点击候选按 Otsu 重新预览。</small>
          <div><small>{rank.notes.join(' · ')}</small></div>
        </details>
        {rank.token && rank.candidates.length > 0 && <button disabled={s.pending || (!s.currentRep && s.reps.length >= 5) || s.currentRep?.token === rank.token}
          onClick={s.keepStatistics}>{s.currentRep?.token === rank.token ? '已保留本图统计' :
            s.currentRep ? '更新本图统计' : '将本图加入代表图'}（{s.reps.length}/5）</button>}
      </>}
      <div className="aw-band-row">
        <button disabled={s.pending || !reviewed} onClick={s.keepParameters}>{saved ? '更新保留参数' : '保留当前参数'}</button>
        <button disabled={s.pending || (!saved && !s.reps.length)} onClick={s.forget}>清除保留内容</button>
      </div>
      <small>仅本次会话。保留后取消选区再换图，留出图无需采样。{s.currentRep && '本图已加入，改画后需重新分析并更新统计。'}</small>
      {saved && <small>#{saved.band} · 目标{saved.polarity === 'dark' ? '暗' : '亮'} · {saved.threshold === null ? 'Otsu 随图重算' : '手动 '+saved.threshold}
        {' · '}{s.preset?.reading} · ≥ {saved.min_area} px{saved.fill && ' · 填孔'}</small>}
      {(saved || s.reps.length > 1) && <>
        <label><input type="checkbox" checked={s.confirmed} disabled={s.pending}
          onChange={e => s.setConfirmed(e.target.checked)}/> 已核实同批次、测量条件一致{saved && saved.threshold !== null && '，手动阈值尺度可比'}</label>
        <div className="annotation-actions">
          {saved && <button disabled={!s.confirmed || s.pending} onClick={() => void s.reuse()}>复用参数</button>}
          {s.reps.length > 1 && <button disabled={!s.confirmed || s.pending} onClick={() => void s.analyze(true)}>分析代表图稳定性</button>}
        </div>
      </>}
    </>}
  </div>;
}
