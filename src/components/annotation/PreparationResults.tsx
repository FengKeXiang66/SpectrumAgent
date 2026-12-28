import { useState, type ReactNode } from 'react';
import { assignmentNames, type SchemeSource } from './scheme-api.ts';
import type { PreparationItem, PreparationJob } from './preparation-api.ts';

const statuses = { queued:'排队中', running:'正在准备', canceling:'正在停止', canceled:'已停止',
  completed:'准备完成', failed:'准备失败', interrupted:'准备中断', empty:'尚未准备' };
const rowStatus = { pending:'等待', processing:'处理中', ready:'可核对', no_candidates:'未检出', failed:'失败', not_attempted:'未尝试' };
const glare = (r:PreparationItem) => !!r.statistics?.subject?.bright_edge;
type Props = {
  job:PreparationJob; running:boolean; working:boolean; following?:boolean; currentId?:string; previewCube?:string;
  recordIds:Set<string>; disabled:boolean; children:ReactNode;
  onOpen(id:string):void; onFollow?():void; onCancel():void; onRetry?():void; onRetryOne?(id:string):void; onAdjust?(row:PreparationItem):void;
};

function details(row:PreparationItem, indexed:boolean) {
  const stats=row.statistics;
  return [
    indexed && row.error?.code==='AUTO_CACHE_MISSING'
      ? '原轮廓不可用，已保留核查与草稿。请核对本图或用单波段方案重新选择范围。' : row.error?.detail,
    row.candidate_count===0 && row.covered_count ? '已有标注覆盖' :
      row.candidate_count!=null ? row.candidate_count+' 个候选' : '',
    stats?.large && '已过滤面积过大的轮廓 '+stats.large+' 个',
    stats?.subject_missing && !stats.large && '未能确定唯一主体',
    stats?.outside_brush && '已跳过未覆盖笔画的候选 '+stats.outside_brush+' 个',
    stats?.purification && '提纯前后 '+stats.purification.before+' → '+stats.purification.after+' px',
    stats?.purification?.skipped.length && '保留 SAM 轮廓 · '+stats.purification.skipped.join('、'),
    row.reused_contours && '已复用轮廓', row.action==='refreshed' && '已更新轮廓',
    stats?.background_removed && '跳过疑似背景 '+stats.background_removed+' 个',
    stats?.skipped_masks && '已忽略其他轮廓 '+stats.skipped_masks+' 个',
    stats?.at_limit && '已达上限，可能漏检', row.cache_notice,
  ].filter(Boolean).join(' · ');
}

export default function PreparationResults({job,running,working,following,currentId,previewCube,recordIds,
  disabled,onOpen,onCancel,onRetry,onRetryOne,onAdjust,onFollow,children}:Props) {
  const [filter,setFilter]=useState<'all'|'glare'|'pending'|'untrimmed'>('all');
  const [query,setQuery]=useState('');
  const [showProgress,setShowProgress]=useState(false);
  const rows=job.items;
  const count=job.total??rows.length;
  const processed=job.processed_count??0;
  const current=rows.find(row=>row.cube_id===job.current_cube_id);
  const ready=rows.filter(row=>row.status==='ready');
  const pending=rows.filter(row=>row.status!=='ready');
  const untouched=rows.filter(r=>r.status==='not_attempted');
  const candidates=ready.filter(r=>r.candidate_count).length;
  const warnings=rows.filter(glare);
  const untrimmed=rows.filter(r=>r.statistics?.purification?.skipped.length);
  const purifying=job.scheme?.steps[2]?.id==='sam_purify';
  const subset=filter==='glare'?warnings:filter==='pending'?pending:filter==='untrimmed'?untrimmed:rows;
  const search=query.trim().toLowerCase();
  const visible=search ? subset.filter(r=>r.display_name.toLowerCase().includes(search)) : subset;
  const next=visible.filter(r=>r.status==='ready').find(r=>glare(r) && recordIds.has(r.cube_id) && r.cube_id!==currentId) ??
    visible.find(r=>r.status==='ready' && recordIds.has(r.cube_id) && r.cube_id!==currentId);
  const name=job.scheme?.name??(job.inner_dark?'亮环内暗区':job.method==='sam'?'SAM 自动选区':'超像素');
  const source=purifying?'按文件夹赋类':assignmentNames[(job.scheme?.class_source??job.mode??(job.inner_dark?'folder':'')) as SchemeSource];
  const step=job.detail;
  const sam=job.method==='sam' && !job.inner_dark && (!job.scheme || job.scheme.steps[0].id==='sam_grid');
  const indexed=job.scheme?.steps[0]?.id==='spectral_index_threshold';
  const large=indexed && rows.some(row=>row.status==='no_candidates' && row.statistics?.large);
  const limit=Number(job.scheme?.steps[2]?.params.max_mask_fraction??.85);
  const title=job.status==='completed' && job.failed_count
    ? (job.failed_count===count?'全部失败':'部分失败') : statuses[job.status];
  const batchRetry=onRetry && !search && filter==='all' && (pending.length>1 || !pending[0]?.retry_single);
  const reason=job.items.some(r=>r.error?.code==='CACHE_MEMORY_BUDGET')?'部分图片超出内存预算，释放内存后可重试。':
    job.items.some(r=>r.error?.code==='REFERENCE_INVALID')?'参考来源或目标状态有变，请重新核对范围。':'';
  return <section className="ap-results" aria-label="批次结果">
    <div role="status">
      <div className="ap-result-title"><strong>{title}</strong><span>已处理 {processed} / {count} 张</span></div>
      <small>{name}{source && ' · '+source}</small>
      {running && <progress aria-label="批量准备进度" max={Math.max(1,count)} value={processed}/>}
      {running && current && (!following || current.cube_id===previewCube) && <p>
        {!following && current.display_name} {step?.phase}
        {step && sam && step.total>0 && ' · '+step.completed+' / '+step.total+(step.phase==='核对候选轮廓'?' 个区域':' 个搜索点')}
      </p>}
    </div>
    {!running && <small>生成时快照（张） · 当前待核查和正式保存张数见标注总览。</small>}
    {job.attempt_count && <small>本次仅重试 {job.attempt_count} 张，以上进度含原批已处理图片。</small>}
    <div className="ap-counts">
      <span><b>{job.method==='sam'?candidates:ready.length}</b>{job.method==='sam'?'有候选':'就绪'}</span>
      {job.method==='sam' && ready.length>candidates && <span><b>{ready.length-candidates}</b>已有区域</span>}
      {!!untouched.length && <span><b>{untouched.length}</b>未尝试</span>}
      {job.method==='sam' && <span><b>{job.empty_count??0}</b>未检出</span>}
      <span><b>{job.failed_count??0}</b>失败</span>
    </div>
    {job.error && <p className="annotation-error" role="alert">{job.error.detail}</p>}
    {job.status==='canceling' && <p>已完成的结果会保留。</p>}
    {!running && reason && <p className="annotation-warning">{reason}</p>}
    {!running && large && <p className="annotation-warning">部分轮廓超过整图面积的 {Number((limit*100).toFixed(6))}%，已过滤。请先检查目标明暗和阈值，确认目标确实较大后可提高轮廓面积上限。</p>}
    {!running && !!untrimmed.length && <p className="annotation-warning">{untrimmed.length} 张有候选保留原轮廓，保存前请查看逐图原因。</p>}
    {!running && !!warnings.length && <p className="ap-glare">{warnings.length} 张有局部强光，建议优先检查边界。</p>}
    {!running && job.method==='sam' && !!ready.length && <small>核对后可在标注总览批量保存，也可打开图片逐张保存。</small>}
    <div className="ap-actions">
      {running && <button disabled={working || job.status==='canceling'} onClick={onCancel}>停止准备</button>}
      {running && onFollow && <button onClick={onFollow}>跟随进度</button>}
      {!following && next && <button className="annotation-primary" disabled={disabled}
        onClick={()=>onOpen(next.cube_id)}>{glare(next)?'优先核对强光图片':'核对已就绪图片'}</button>}
      {!following && !running && !!pending.length && (job.dialogue_owned
        ? <small>请回原对话核对重试范围。</small>
        : !onRetry ? <small>整批重试需切回原处理范围。</small>
        : batchRetry &&
          <button disabled={disabled} onClick={onRetry}>重试未就绪项（{pending.length}）</button>)}
    </div>
    {!running && !job.dialogue_owned && !!pending.length && <small>重试沿用本批参数。{batchRetry && '整批操作会核验全部 '+count+' 张，包含未检出图片。'}</small>}
    {children}
    {running && !following && !!rows.length && <button type="button" className="aw-link"
      aria-expanded={showProgress} onClick={()=>setShowProgress(value=>!value)}>
      {showProgress?'收起逐图进度':'查看逐图进度'}
    </button>}
    {!following && (!running || showProgress) && !!rows.length && <>
      <div className="ap-filters" role="group" aria-label="筛选逐图结果">
        <button aria-pressed={filter==='all'} onClick={()=>setFilter('all')}>全部 {rows.length}</button>
        {(!!untrimmed.length || filter==='untrimmed') && <button aria-pressed={filter==='untrimmed'} onClick={()=>setFilter('untrimmed')}>保留原轮廓 {untrimmed.length}</button>}
        {(!!warnings.length || filter==='glare') && <button aria-pressed={filter==='glare'} onClick={()=>setFilter('glare')}>强光 {warnings.length}</button>}
        {(!!pending.length || filter==='pending') && <button aria-pressed={filter==='pending'} onClick={()=>setFilter('pending')}>未就绪 {pending.length}</button>}
      </div>
      {rows.length>8 && <input type="search" aria-label="搜索结果图片" placeholder="搜索图片名称" value={query} onChange={e=>setQuery(e.target.value)}/>}
      <ul className="ap-result-list" key={filter+query}>
        {visible.map(r=>{
          const here=r.cube_id===currentId;
          const available=recordIds.has(r.cube_id);
          const empty=r.status==='no_candidates';
          const canOpen=available && (r.status==='ready' || empty || (!running && r.status==='failed'));
          const retry=available && !running && r.retry_single && (r.status==='failed'||r.status==='not_attempted');
          const open=empty?'手工补标':'核对';
          const detail=details(r,indexed);
          return <li key={r.cube_id}>
            <div><strong>{r.display_name}</strong>
              <small>{rowStatus[r.status]}{glare(r) && <b> · 强光</b>}{detail && detail.length<=60 && ' · '+detail}</small>
              {detail.length>60 && <details><summary>{detail.slice(0,36)}…</summary><small>{detail}</small></details>}
            </div>
            <div className="ap-row-actions">
              {retry && onRetryOne && <button className="annotation-primary" disabled={disabled}
                onClick={()=>onRetryOne(r.cube_id)}>{r.status==='failed'?'重试本图':'继续本图'}</button>}
              {available && empty && !running && onAdjust && <button disabled={disabled} onClick={()=>onAdjust(r)}>仅调本图参数</button>}
              {canOpen && (here?<small>当前图</small>:<button disabled={disabled} aria-label={'打开'+open+' '+r.display_name}
                onClick={()=>onOpen(r.cube_id)}>{open}</button>)}
            </div>
          </li>;
        })}
        {!visible.length && <li>没有匹配的图片</li>}
      </ul>
    </>}
  </section>;
}
