import type { SendAction } from './ui-actions';
import {useEffect,useState} from 'react';
import {agent,type ForegroundProbe} from './api';

type ProbeProps = {
  probeId:string;revision:number;
  sessionId:string;enabled:boolean;canAct:boolean;send:SendAction;
};

export function holdoutBlocked(error:unknown){
  return (error as {context?:{reason_code?:string}}|null)?.context?.reason_code==='probe_blocked_on_holdout';
}

export const holdoutNotice='当前输入包含留出图片或关联组，为防泄漏不生成前景预览图。可在「微调参数」中手填固定前景参数，或关闭前景筛选。';

export default function ForegroundProbeCard({sessionId,enabled,...props}:ProbeProps) {
  const [probe,setProbe]=useState<ForegroundProbe|null>(null);
  const [error,setError]=useState('');
  useEffect(()=>{
    setProbe(null);
    setError('');
    if(!enabled)return;
    let current=true;
    void agent.foregroundProbe(sessionId).then(value=>{if(current)setProbe(value);}).catch(e=>{if(current)setError(holdoutBlocked(e)?holdoutNotice:'无法读取前景预览，请重新探查前景。');});
    return()=>{current=false;};
  },[sessionId,enabled]);
  if(!enabled)return <p role="status">引擎不可用，暂时无法核对前景建议。</p>;
  if(error)return <p role="alert">{error}</p>;
  if(!probe)return <p role="status">正在读取前景探查预览…</p>;
  return <ForegroundSuggestion {...props} probe={probe}/>;
}

export function ForegroundSuggestion({probe,revision,probeId,canAct,send}:
  Omit<ProbeProps,'sessionId'|'enabled'> & {probe:ForegroundProbe}) {
  if(!probe.current || !probeId || probe.probe_id!==probeId || probe.revision!==revision)
    return <p role="alert">这次探查已失效，请重新探查前景。</p>;
  const threshold=probe.suggestion.threshold;
  const off=probe.suggestion.mode==='none';
  return <section className="draft-group draft-probe" aria-label="前景探查">
    <h3>前景建议 · {probe.sample} · 抽样 {probe.rows} 行</h3>
    <p>{probe.note}</p>
    {probe.png_base64&&<img className="experiment-plot" src={'data:image/png;base64,'+probe.png_base64} alt="前景筛选采样预览，黑色为低亮度，浅灰为边缘"/>}
    {probe.sample_retained!==undefined&&<p>{typeof threshold==='number'&&<>亮度阈值 {Number(threshold.toPrecision(6))} · </>}
      采样保留 {(probe.sample_retained*100).toFixed(1)}% · 估计左／右边缘 {probe.estimated_left}／{probe.estimated_right} 列</p>}
    <p>预览仅代表这张图。选择后更新整批方案，确认推理后才会执行。</p>
    <div className="work-actions">
      {!off && <button type="button" className="draft-primary" disabled={!canAct} onClick={()=>send({kind:'inference_probe',action:'adopt',revision,probe_id:probeId})}>采用前景建议</button>}
      <button type="button" disabled={!canAct} onClick={()=>send({kind:'inference_probe',action:'disable',revision,probe_id:probeId})}>关闭前景筛选</button>
    </div>
  </section>;
}
