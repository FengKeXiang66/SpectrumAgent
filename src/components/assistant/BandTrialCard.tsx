import { useEffect, useMemo, useRef, useState } from 'react';
import { agent, type BandApplied, type BandTrialView } from './api';
import type { AssistantSession } from './useSession';
import './bandTrial.css';

const percent = (n?: number) => n == null ? '不可比' : n>0 && n<.0001 ? '<0.01%' : (100*n).toFixed(2)+'%';
const signed = (n?:number) => n==null ? '—' : (n>0?'+':'')+n;
const weights = {balanced:'平衡 1∶1',target:'优先保留目标 2∶1',background:'优先减少背景 1∶2',gentle_background:'略偏少选背景 2∶3'};
const src = (data: string) => 'data:image/png;base64,' + data;

// Only fill the composer with a reading request. Declarations always come from the user.
export function BandEligibilityChoices({session}: {session: AssistantSession}) {
  const entries = session.state.entries;
  const start = entries.reduce((last,e,i)=>e.event==='user' ? i : last, 0);
  const step = entries.slice(start).find(e=>e.event==='step' && ['annotations.band_eligibility','annotations.band_validation'].includes(e.data.tool));
  if (step?.event!=='step' || step.data.status!=='ok' || !session.active || !session.canSend) return null;
  const facts = step.data.result_summary;
  const options = new Map<string,string>();
  const scopes = String(facts.scope_options ?? '').split(',');
  for (const [key,label] of Object.entries({session:'会话清单',workspace:'训练清单',intake:'导入清单'})) {
    if (scopes.includes(key)) options.set(label, label);
  }
  for (const key of Object.keys(facts)) {
    const number = /^choice_(\d+)$/.exec(key)?.[1];
    if (!number) continue;
    const label = '第'+number+'张';
    options.set(label, facts['image_'+number] ? label+'的核验依据是什么？' : '核验'+label);
  }
  if (typeof facts.page==='number' && typeof facts.pages==='number' && facts.eligible==null) {
    if (facts.page>1) options.set('上一页','验证清单第'+(facts.page-1)+'页');
    if (facts.page<facts.pages) options.set('下一页','验证清单第'+(facts.page+1)+'页');
  }
  if (!options.size) return null;
  return <div className="band-controls" aria-label="填写验证追问">
    {[...options].map(([label,text])=><button type="button" key={label} title={text}
      disabled={!!session.content} onClick={()=>session.editComposer(text)}>{label}</button>)}
  </div>;
}

type CardProps = { session:AssistantSession; group:string; initial?:boolean; level?:unknown };

function settings({polarity,min_area,fill,picks}:BandTrialView['selection']) {
  return `${polarity==='bright'?'亮 >':'暗 ≤'} · 最小 ${min_area} px · ${fill?'填孔':'不填孔'} · ${picks ? picks+' 次点选':'全部达标域'}`;
}

function Comparison({ view, session, group }: CardProps & {view:BandTrialView}) {
  const [difference, setDifference] = useState(false);
  const [zoom, setZoom] = useState(1);
  const [position, setPosition] = useState(Math.max(0,view.rows.findIndex(r=>r.letter===view.selected)));
  const [zoomIndex,setZoomIndex] = useState(0);
  const dialog = useRef<HTMLDialogElement>(null);
  const { images, rows } = view;
  const active = rows[position];
  const magnified = rows[zoomIndex];
  const applyRef = view.apply_refs?.[active.letter];
  const canvas = session.workspace.band_canvas;
  const unavailable = !canvas ? '请返回当前图片打开标注画布。' : canvas.unfinished ? '请先完成画布操作。'
    : session.state.pending ? '请先处理正在等待确认的操作。' : session.sendBlockedReason;
  const reason = unavailable || active.error || view.blocked || (!view.current ? '历史组仅可查看或作为续改基准，请重新试算后应用。'
    : 'unmatched_picks' in active && active.unmatched_picks ? '点选全部落空，预览显示全部达标域。请重新点选或明确清空点选后重算。'
    : !canvas?.label_id ? '请先选择类别并重新试算。' : ('error' in active || !active.available) ? '没有可新增像素。'
    : !applyRef ? '该方案已失效，请重新试算。' : '');
  const canCompare = rows.some(r => images['diff'+r.letter]);
  const controls = (zooming=false) => <div className="band-controls">
    {rows.map((r,i) => <button key={r.letter} type="button" aria-pressed={(zooming?zoomIndex:position)===i}
      onClick={()=>zooming?setZoomIndex(i):setPosition(i)}>{r.letter}{i===0?' 基准':''}</button>)}
    {canCompare && <button type="button" aria-pressed={difference}
      onClick={()=>setDifference(v=>!v)}>与 A 的差异</button>}
  </div>;
  const legend = <div className="band-legend">
    <span>{difference?'共同保留':'候选未选'}</span>
    <span>{difference?'消失':view.known?'已有占用':'已选'}</span>
    {(difference || view.known) && <span>{difference?'新增':'可新增'}</span>}
  </div>;
  const picture = (letter:string) => {
    const layer = images[difference ? 'diff'+letter : letter];
    return <div className="band-layers">
      <img src={src(images.base)} alt="基准 A 的灰度底图"/>
      {layer && <img src={src(layer)} alt={letter+(difference?' 差异区域':' 分割结果')}/>}
    </div>;
  };
  return <>
    <div className="band-target"><strong>{view.image} → {view.label || '尚未选择类别'}</strong>
      <div>{view.width} × {view.height} · {view.reading} · {view.current?'最新组':'历史组'}</div>
      {view.evidence==='L1' && <>
        <div>已画目标 {view.drawn_target} / 背景 {view.drawn_background} px · 共同有效 {view.common_target} / {view.common_background} px</div>
        <div className="band-warning">同一批笔画用于推荐和比较，结果可能偏乐观，不能外推整图。</div>
        {rows.some(r=>!('error' in r) && !r.shared) && <div>共同有效笔画不足，仅列各项结果。</div>}
        {view.inherited_channel && <div>沿用原 {view.inherited_channel} 的通道和设置，A 按笔画重新求值。</div>}
      </>}
      {view.parent && <div>原组 {view.parent} → 基准 A，调整后 B · {view.changes?.join('，')}</div>}
      {view.selected && <div>续改基准已选 {view.selected}</div>}
    </div>
    {controls()}
    <div className="band-grid">
      {rows.map((row,i) => <button key={row.letter} type="button" className="band-tile"
        data-current={i===position} onClick={()=>{setZoomIndex(i);setZoom(1);dialog.current?.showModal();}}>
        {'error' in row ? <span>{row.letter} · {row.error}</span> : <>
          {picture(row.letter)}
          <strong>{row.letter} · #{row.channel.index} · {row.source} {row.threshold}</strong>
          <span>{row.channel.wavelength ?? '波长未知'} {row.channel.unit ?? '单位未知'} · {percent(row.coverage)}</span>
          <span>{settings(row.selection)}</span>
          {row.local && <>
            <span className="band-local">目标保留 {row.local.selected.hits}/{row.local.selected.target} · {percent(row.local.selected.retention)}</span>
            <span>背景误选 {row.local.selected.false_hits}/{row.local.selected.background} · {percent(row.local.selected.false_rate)}</span>
            {row.hits_delta!=null && <span>共同笔画较 A · 保留 {signed(row.hits_delta)} / 误选 {signed(row.false_delta)}</span>}
            {row.changed_fraction!=null && <span>阈值变化 {signed(row.threshold_delta)} · 选区变化 {percent(row.changed_fraction)} · 小域 {signed(row.small_delta)}</span>}
          </>}
          <span>预计新增 {row.available??'未知'} px</span>
          {row.added!=null && <span>+{row.added} / −{row.lost} px</span>}
        </>}
      </button>)}
    </div>
    {legend}
    <div>共同有效区 {view.common} px · 点击缩略图放大{difference && ' · A 显示底图'}</div>
    <section>
      <strong>当前选择 {active.letter}</strong>
      {!('error' in active) && <> · #{active.channel.index} · {active.source} {active.threshold}
        <div>{settings(active.selection)} · 预计新增 {active.available??'未知'} px</div>
        {active.local && <div>目标笔画读数{active.selection.polarity==='bright'?'偏亮':'偏暗'} · 差异比 {active.local.contrast} · 同向邻带 {active.local.neighbors}
          {' · '}{weights[active.local.preference]}</div>}</>}
      <div className="band-controls band-actions">
        <button type="button" disabled={!!unavailable || !!active.error}
          onClick={()=>void session.sendAction({kind:'band_trial_select',group,letter:active.letter})}>基于此方案调整</button>
        <button type="button" className="band-apply" disabled={!!reason}
          onClick={()=>{if (!reason && applyRef) void session.sendAction({kind:'band_trial_apply',group,
            letter:active.letter,apply_ref:applyRef});}}>应用 {active.letter} 到当前草稿</button>
      </div>
      <div role="status">{reason || '只添加原图空白像素，可撤销。正式版本须另行保存。'}</div>
    </section>
    <details>
      <summary>参数和统计明细</summary>
      {rows.map(r => <section key={r.letter}>
        <strong>{r.letter} · {r.error ?? r.source}</strong>
        {r.channel && <div>原始第 {r.channel.original} 个 · #{r.channel.index} · 有效第 {r.channel.valid_position} 个
          {r.channel.requested!=null && <div>请求 {r.channel.requested} {r.channel.requested_unit} → {r.channel.wavelength} {r.channel.unit}
            （偏差 {Number(r.channel.delta_nm?.toPrecision(6))} nm，容差 {r.channel.tolerance_nm} nm）</div>}</div>}
        {!('error' in r) && <>
          <div>{settings(r.selection)} · 阈值 {r.threshold}</div>
          {r.local && <>
            <div>笔画读数 · 稳健差异比 {r.local.contrast}，同向邻带 {r.local.neighbors}，初筛分 {r.local.score}</div>
            <div>建议阈值 {r.local.suggested} · 漏选率与误选率权重 {weights[r.local.preference]}</div>
            <div>当前阈值初筛 · 目标保留 {r.local.raw.hits}/{r.local.raw.target}，背景误选 {r.local.raw.false_hits}/{r.local.raw.background}</div>
            <div>最终选中 · 目标漏选 {r.local.selected.missed}/{r.local.selected.target}，背景误选 {r.local.selected.false_hits}/{r.local.selected.background}</div>
            {r.shared && <div>共同有效笔画 · 目标保留 {r.shared.hits}/{r.shared.target}，背景误选 {r.shared.false_hits}/{r.shared.background}</div>}
          </>}
          <div>范围 {r.distribution.low} 至 {r.distribution.high} · 中位 {r.distribution.median}</div>
          <div>候选 {r.candidates} px / {r.components} 域 · 选中 {r.pixels} / {r.valid} 有效像素
            （{percent(r.coverage)}） · 共同区覆盖 {percent(r.common_coverage)}</div>
          <div>{r.kept} 个选中域 · 面积最小 / 中位 / 最大 {r.area_min??'—'} / {r.area_median??'—'} / {r.area_max??'—'} px</div>
          <div>≤ {view.small_limit} px 的小域 {r.small} 个
            {r.added!=null && <> · 其中新增 {r.small_added_pixels} px，A 小域消失 {r.small_lost_pixels} px</>}</div>
          {(r.small_added_at || r.small_lost_at) && <div>小域变化首个像素（原图左上角起算，x, y）
            {r.small_added_at && <> · 新增 ({r.small_added_at.join(', ')})</>}
            {r.small_lost_at && <> · 消失 ({r.small_lost_at.join(', ')})</>}</div>}
          <div>{view.known?'草稿与自动层':'仅草稿'}重叠 {r.overlap} px · 可新增 {r.available??'未知'}</div>
          {r.missed && <div>末次点选未命中候选。</div>}
        </>}
      </section>)}
      {view.evidence==='L1' && <div className="band-note">{view.notes.join(' ')} 初筛按中位数差与离散度、有效样本量、信号和原始邻带支持排序。分数不代表独立评价。</div>}
    </details>
    <div className="band-note">{view.evidence==='L1'?view.notes[0]:view.notes.join(' ')} 连通域数不等于物体数，覆盖率不代表准确率。</div>
    <dialog ref={dialog} className="band-dialog" aria-label="放大比较波段结果">
      <div className="band-controls">
        <strong>仅试算，未修改标注</strong>
        <button type="button" onClick={()=>dialog.current?.close()}>关闭</button>
      </div>
      {controls(true)}
      {legend}
      <label>缩放 {zoom}× <input type="range" min="1" max="6" step=".5" value={zoom}
        onChange={e=>setZoom(Number(e.target.value))}/></label>
      <div>{magnified.letter} · {'error' in magnified ? magnified.error : (difference && !zoomIndex ? 'A 灰度底图' :
        '#'+magnified.channel.index+' · '+magnified.source+' '+magnified.threshold+' · '+percent(magnified.coverage))}</div>
      <div className="band-viewport">
        <div style={{width:zoom*100+'%'}}>{!magnified.error && picture(magnified.letter)}</div>
      </div>
    </dialog>
  </>;
}

export default function BandTrialCard({session, group, initial=false, level}:CardProps) {
  const [open,setOpen] = useState(initial);
  const [retry,setRetry] = useState(0);
  const [result,setResult] = useState<{key:string; data:BandTrialView|BandApplied}>();
  const [problem,setProblem] = useState('');
  const sessionId=session.active?.id;
  const identity=useMemo(()=>JSON.stringify(session.workspace),[session.workspace]);
  const busy=session.state.busy || session.active?.request?.status==='running';
  const applied = session.state.entries.find(e=>e.event==='step' && e.data.tool==='band_trial_apply'
    && e.data.status==='ok' && e.data.result_summary.stage==='applied' && e.data.result_summary.band_group===group);
  const history = applied?.event==='step' ? applied.data.result_summary : undefined;
  const key=JSON.stringify([sessionId,group,identity,session.active?.history_watermark,retry]);
  const view=result?.key===key ? result.data : undefined;
  useEffect(()=>{
    setResult(undefined); setProblem('');
    if (history || !open || !sessionId || busy) return;
    let live = true, timer:number|undefined;
    void agent.bandTrial(sessionId,group,JSON.parse(identity)).then(data=>{
      if (!live) return;
      setResult({key,data});
      if (!('stage' in data)) timer=window.setTimeout(()=>{
        setResult(undefined);setProblem('已过期，请重新试算。');
      },data.expires_in*1000);
    }).catch(()=>{if (live) setProblem('对比组已过期，或笔画、图片、类别、焦点及画布状态已变。请在当前图选择类别后重新试算。');});
    return ()=>{live=false;window.clearTimeout(timer);};
  },[sessionId,group,open,identity,key,busy,history]);
  const receipt=history ?? (view && 'stage' in view ? view : undefined);
  return <details className="band-trial" open={open} onToggle={e=>setOpen(e.currentTarget.open)}>
    <summary>波段对比 · {(receipt?.evidence ?? view?.evidence ?? level)==='L1'?'L1 当前笔画辅助推荐':'L0 仅形态'}{receipt?' · 已应用到草稿':view?' · 仅试算，未修改标注':''}</summary>
    {busy ? <div role="status">{session.bandApplying?'正在处理波段操作…':'正在等待会话回执…'}</div>
      : receipt ? <div className="band-receipt">{receipt.image} · {receipt.letter} → {receipt.label}
        <div>实际新增 {receipt.added} px · 修订 {receipt.before} → {receipt.revision}</div>
        本次仅更新草稿，正式版本{receipt.saved_version ?? '（尚无）'}未变。保存请使用工作台入口。</div>
      : problem ? <div role="status">{problem}<button type="button" onClick={()=>setRetry(n=>n+1)}>重新读取</button></div>
      : view && 'rows' in view ? <Comparison session={session} group={group} view={view}/> : <div>正在核对本地结果…</div>}
  </details>;
}
