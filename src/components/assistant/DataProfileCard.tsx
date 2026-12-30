import {useEffect,useState} from 'react';
import {agent,type DataProfile,type DataProfileComparisonMetric,type DataProfileDistance,type DataProfileMetric,type DataProfilePlotName} from './api';
import type { SendAction } from './ui-actions';
import { BandReuse } from './BandReuse';
import {requestError} from './sse';

const metricLabels = {sam_deg:'光谱角 SAM (°)',cosine:'余弦距离',euclidean:'欧氏距离'} as const;
const metrics = Object.keys(metricLabels) as DataProfileMetric[];
const plotLabels = {'mean_curves.png':'均值光谱与标准差','band_separability.png':'逐波段可分性（ANOVA F）',
  'processed_mean_curves.png':'预处理后均值光谱与标准差','processed_band_separability.png':'预处理后逐波段／分量可分性（ANOVA F）'} as const;
const views = {compare:'前后对比',raw:'原始输入',processed:'预处理后'} as const;
type ProfileView = keyof typeof views;
const sources = {project_csv:'项目 CSV',workspace_annotations:'已保存 ENVI 标注',active_draft:'当前草稿训练侧'} as const;
const number = (value:number|null) => value === null ? '—' : Number(value.toPrecision(5)).toLocaleString('zh-CN',{maximumSignificantDigits:5});
type Props = {onAction?:SendAction;bandsDisabled?:boolean;sessionId:string;profileId:string;enabled:boolean;activeRevision?:number;adviceInChat?:boolean};

export function ProfileMetricButtons({metric,select,available,direction='sam_deg'}:{
  metric:DataProfileMetric;select:(value:DataProfileMetric)=>void;available:DataProfileMetric[];direction?:DataProfileMetric;
}) {
  const angular=metric!=='euclidean';
  const unit=available.includes(direction) ? direction : available.find(key=>key!=='euclidean');
  return <div className="work-actions" role="group" aria-label="距离指标">
    <button type="button" disabled={!unit} aria-pressed={angular}
      onClick={()=>unit && !angular && select(unit)}>光谱角（方向距离）</button>
    <button type="button" disabled={!available.includes('euclidean')} aria-pressed={!angular}
      onClick={()=>select('euclidean')}>欧氏距离</button>
    {angular && <div className="profile-units" role="group" aria-label="方向距离单位">
      <button type="button" disabled={!available.includes('sam_deg')} aria-pressed={metric==='sam_deg'}
        onClick={()=>select('sam_deg')}>角度 (°)</button>
      <button type="button" disabled={!available.includes('cosine')} aria-pressed={metric==='cosine'}
        onClick={()=>select('cosine')}>余弦距离 (1 - cos)</button>
    </div>}
  </div>;
}

function Matrix({stat,ratio}:{stat:DataProfileDistance;ratio:boolean}) {
  const matrix = ratio ? stat.separability : stat.between;
  const label = ratio ? '可分性比值' : '类间中心距离';
  const closest = stat.closest;
  return <div className="spectral-preview"><table>
    <caption>{label}</caption>
    <thead><tr><th scope="col">类别</th>{stat.within.map(row=><th scope="col" key={row.name}>{row.name}</th>)}</tr></thead>
    <tbody>{matrix.map((values,i)=><tr key={stat.within[i].name}><th scope="row">{stat.within[i].name}</th>
      {values.map((value,j)=>{
        const pair = [stat.within[i].name,stat.within[j].name];
        const highlighted = !!closest && pair.includes(closest.first) && pair.includes(closest.second);
        return <td key={j} className={highlighted ? 'profile-nearest' : undefined}>{number(value)}</td>;
      })}
    </tr>)}</tbody>
  </table></div>;
}

function PairComparison({stat}:{stat:DataProfileComparisonMetric}) {
  const pairLabel = (pair:DataProfileDistance['closest']) => pair ? pair.first+' 与 '+pair.second+'（S = '+number(pair.ratio)+'）' : '无法计算';
  return <section aria-label="成对可分性对照">
    <p>平均可分性 S · {number(stat.mean_separability_before)} → {number(stat.mean_separability_after)}（变化 {number(stat.delta_mean_separability)}）</p>
    <p>最易混淆类别对 · 处理前 {pairLabel(stat.before_closest)} → 处理后 {pairLabel(stat.after_closest)}</p>
    <div className="spectral-preview"><table><caption>成对可分性对照</caption><thead><tr>
      {['类别对','处理前距离','处理后距离','处理前 S','处理后 S','变化 ΔS'].map(label=><th scope="col" key={label}>{label}</th>)}
    </tr></thead><tbody>{stat.pairs.map(row=><tr key={JSON.stringify([row.first,row.second])}>
      <th scope="row">{row.first} 与 {row.second}</th>
      {[row.before_distance,row.after_distance,row.before_ratio,row.after_ratio,row.delta_ratio].map((v,i)=><td key={i}>{number(v)}</td>)}
    </tr>)}</tbody></table></div>
    <p>可分性 S = 类间中心距离 ÷ 两类的类内距离标准差均值。无法计算时显示「—」。</p>
  </section>;
}

export function ProfileDetails({profile,metric,onSelectMetric,view='compare',onView,onAction,bandsDisabled}:{onAction?:SendAction;bandsDisabled?:boolean;profile:DataProfile;metric:DataProfileMetric;
  onSelectMetric?:(value:DataProfileMetric)=>void;view?:ProfileView;onView?:(value:ProfileView)=>void}) {
  const comparison=profile.preprocessing_comparison;
  const processed=comparison?.available && view==='processed';
  const stage=processed ? comparison.processed : profile;
  const range=processed ? comparison.output_wavelength_range_nm : profile.wavelength_range_nm;
  const {quality}=stage;
  const bands = stage.top_bands;
  const ranking = (start:number,end:number) => <ol start={start+1} className="profile-bands">
    {bands.slice(start,end).map(row=><li key={row.band}>
      {range ? number(row.position)+' nm' : '特征 '+row.band} · F {number(row.score)}</li>)}</ol>;
  const [direction,setDirection]=useState<DataProfileMetric>('sam_deg');
  const comparing=comparison?.available && view==='compare';
  const available = metrics.filter(key => comparing ? !!comparison.metrics[key] : !!stage.distances[key]);
  if (available.length && !available.includes(metric)) metric=available[0];
  const stat = stage.distances[metric];
  return <>
    <p><strong>{profile.source_name}</strong> · {sources[profile.source_kind]}{profile.source_table_id&&' · '+profile.source_table_id.slice(0,8)}</p>
    <p>{profile.source_note}</p>
    {comparison?.available&&<>
      <p><strong>{comparison.pipeline_label}</strong> · {comparison.training_only_note}</p>
      <div className="work-actions" role="group" aria-label="体检视角">{(Object.keys(views) as ProfileView[]).map(key=>
        <button key={key} type="button" aria-pressed={key===view} onClick={()=>onView?.(key)}>{views[key]}</button>)}</div>
    </>}
    {profile.target_distribution&&<section><strong>连续目标分布</strong>
      <p>{profile.target_distribution.n} 个有效值 · 均值 {profile.target_distribution.mean?.toFixed(4)} · 标准差 {profile.target_distribution.std?.toFixed(4)}</p>
      <p>最小 / 中位 / 最大 · {profile.target_distribution.min} / {profile.target_distribution.median} / {profile.target_distribution.max}
        · 缺失 {profile.target_distribution.missing} · 非有限 {profile.target_distribution.nonfinite}</p></section>}
    <p>有效观测 {profile.valid_count.toLocaleString()} / {profile.total_count.toLocaleString()} · {processed ? comparison.output_feature_count : profile.feature_count} 个特征
      {range ? ' · '+range.map(number).join('–')+' nm' : ' · 按特征序号显示'}</p>
    {!processed&&<p>{profile.sg_note ?? (profile.sg_ready ? '波长等距，可继续核对 SG 窗口等参数。'
      : range && profile.equidistant===false ? '波长非等距，须先对齐等距网格再做 SG。' : '波长轴或波段数暂不满足直接做 SG 的条件。')}</p>}
    <p className="profile-note">{profile.notice}。</p>
    {profile.target_distribution
      ? profile.sampled&&<p className="profile-note">整体光谱曲线抽样 {profile.cap_per_class.toLocaleString()} 条 · 随机种子 {profile.seed}</p>
      : profile.cap_per_class&&<p className="profile-note">每类上限 {profile.cap_per_class.toLocaleString()} 条 · {profile.sampled
      ? '距离、曲线与 F 值按类无放回抽样，随机种子 '+profile.seed : '未超上限，使用全部有效观测'}。</p>}
    {profile.imbalanced&&<p className="draft-unapplied">样本分布不平衡，最多类约为最少类的 {number(profile.imbalance_ratio)} 倍。</p>}
    <p>含 NaN {quality.nan_rows} 行 · 含 Inf {quality.inf_rows} 行 · 零方差 {quality.zero_variance_rows} 行
      {' · '}全零 {quality.all_zero_rows} 行 · 零或极小范数 {quality.small_norm_rows} 行（距离计算跳过）</p>
    {profile.classes.length>0&&<div className="spectral-preview"><table>
      <caption>观测分布</caption><thead><tr><th scope="col">类别</th><th scope="col">观测数</th>
        <th scope="col">占比</th><th scope="col">入选／有效</th></tr></thead>
      <tbody>{profile.classes.map(row=><tr key={row.name}><th scope="row">{row.name}</th><td>{row.count}</td>
        <td>{(row.fraction*100).toFixed(1)}%</td><td>{row.selected_count} / {row.valid_count}</td></tr>)}</tbody>
    </table></div>}
    {comparison?.available===false&&<p className="draft-unapplied">无法完成「{comparison.pipeline_label}」对比：{comparison.reason}。以下为原始输入体检。</p>}
    {stage.distance_note&&<p>{stage.distance_note}</p>}
    {available.length > 0 && onSelectMetric && <ProfileMetricButtons metric={metric} direction={direction} available={available}
      select={value=>{if(value!=='euclidean')setDirection(value);onSelectMetric(value);}}/>}
    {comparing ? comparison.metrics[metric] && <PairComparison stat={comparison.metrics[metric]}/> : <>
    {stat&&<section aria-label={metricLabels[metric]}>
      <h4>{metricLabels[metric]}</h4><p>{stat.explanation}</p>
      {stat.note&&<p>{stat.note}</p>}
      {stat.closest&&<p className="profile-nearest">可分性比值最低 · {stat.closest.first} 与 {stat.closest.second}（{number(stat.closest.ratio)}）。
        这两类在当前数据中较难区分，仍需用独立测试验证。</p>}
      {!stat.closest&&!stat.note&&<p>类内距离的标准差过小，暂无法按可分性比值判断最相近的类别对。</p>}
      {!!stat.within.length&&<div className="spectral-preview"><table>
        <caption>类内样本到本类中心的距离</caption>
        <thead><tr><th scope="col">类别</th><th scope="col">观测数</th><th scope="col">均值</th><th scope="col">标准差</th><th scope="col">中位数</th></tr></thead>
        <tbody>{stat.within.map(row=><tr key={row.name}><th scope="row">{row.name}</th><td>{row.n}</td>
          <td>{number(row.mean)}</td><td>{number(row.std)}</td><td>{number(row.median)}</td></tr>)}</tbody>
      </table></div>}
      {!!stat.between.length&&<><Matrix stat={stat} ratio={false}/><Matrix stat={stat} ratio/>
        <p>可分性比值 = 中心距离 ÷ 两类的类内距离标准差均值。分母过小时显示为「—」。</p></>}
    </section>}
    {stage.band_note&&<p>{stage.band_note}</p>}
    {!!stage.top_bands.length&&<section><h4>{processed&&!range?'Top 差异分量':'Top 差异波段'}</h4>
      {ranking(0,15)}
      {bands.length>15&&<details><summary>展开其余排名（共 {bands.length} 个）</summary>{ranking(15,bands.length)}</details>}
      {range&&!processed&&onAction&&bands.length>=2&&<BandReuse waves={bands.map(row=>row.position)}
        onAction={onAction} disabled={bandsDisabled}/>}
      {stage.high_score_ranges.some(row=>row.first_band!==row.last_band)&&<p>相邻高分区间 · {
        stage.high_score_ranges.filter(row=>row.first_band!==row.last_band)
          .map(row=>number(row.start)+'–'+number(row.stop)+(range?' nm':'')).join('、')}</p>}
    </section>}
    </>}
  </>;
}

function ProfilePlot({sessionId,profileId,enabled,name}:Props & {name:DataProfilePlotName}) {
  const [retry,setRetry] = useState(0);
  const [url,setUrl] = useState('');
  const [error,setError] = useState('');
  useEffect(()=>{
    if (!enabled) return;
    let active=true;
    setUrl('');setError('');
    void agent.dataProfilePlot(sessionId,profileId,name)
      .then(plot=>{if(active)setUrl('data:image/png;base64,'+plot.png_base64);},
        failure=>{if(active)setError(requestError(failure));});
    return ()=>{active=false;};
  },[enabled,sessionId,profileId,name,retry]);
  return <figure className="profile-plot">
    <figcaption>{plotLabels[name]}</figcaption>
    {url ? <img src={url} alt={plotLabels[name]}/> : error ? <p role="alert">{error} <button type="button" disabled={!enabled}
      onClick={()=>setRetry(retry+1)}>重试图像</button></p> : <p role="status">{enabled?'正在加载图像…':'等待本机引擎恢复。'}</p>}
  </figure>;
}

export function AnalysisBrief({profile,adviceInChat}:{profile:DataProfile;adviceInChat?:boolean}){
  const data=profile.analysis!;
  const groups=data.group_count;
  return <div className="analysis-brief">
    <div className="analysis-scope">仅训练集 · {number(profile.total_count)} 条光谱
      {groups!=null&&' · '+groups+' 组'}{data.kind==='classification'&&' · '+profile.classes.length+' 类'}
    </div>
    <p>{data.findings}</p>
    <p className={data.status==='review'?'draft-warning':'analysis-plan'}>
      <b>{data.status==='review'?'请先复核':'建模建议'}</b>　{data.plan}</p>
    {data.cautions.some(t=>t!==data.plan)&&<details className="profile-cautions" open={data.status==='review'}>
      <summary>数据限制与注意事项</summary>
      {data.cautions.filter(t=>t!==data.plan).map(t=><small key={t}>{t}</small>)}
    </details>}
    {profile.ai_advice&&!adviceInChat&&<p className="profile-note"><b>AI 解读</b>　{profile.ai_advice}</p>}
  </div>;
}

function Projection({profile}:{profile:DataProfile}){
  const p=profile.analysis?.pca;
  if(!p)return null;
  const palette=['#007c87','#cc6a27','#565cbd','#9a4377','#59942a','#355c77','#ad8d12','#964738','#006dd4','#62369a','#477763','#474851'];
  const color=(label:string)=>palette[profile.classes.findIndex(c=>c.name===label)]??'#51637d';
  return <figure className="profile-pca"><figcaption>训练光谱分布 · PCA</figcaption>
    <svg viewBox="0 0 470 210" role="img" aria-label="训练集主成分散点图">
      <path d="M10 105H460M235 8V202" stroke="#c0d6df"/>
      {p.points.map(([x,y,label],i)=><circle key={i} cx={235+x*218} cy={105-y*96} r="2.4" opacity=".67" fill={color(label)}/>)}
    </svg>
    <div>{profile.classes.map(c=><span style={{color:color(c.name)}} key={c.name}>● {profile.analysis?.labels?.[c.name]??c.name}　</span>)}</div>
    <small>横轴 PC1 解释 {(p.share[0]*100).toFixed(1)}% 的方差，纵轴 PC2 解释 {(p.share[1]*100).toFixed(1)}%。
      用 {number(p.count)} 条训练光谱拟合，展示 {p.points.length} 条。分布不代表准确率。</small>
  </figure>;
}

export default function DataProfileCard({onAction,bandsDisabled,sessionId,profileId,enabled,activeRevision,adviceInChat}:Props) {
  const [profile,setProfile] = useState<DataProfile>();
  const [error,setError] = useState('');
  const [retry,setRetry] = useState(0);
  const [metric,setMetric] = useState<DataProfileMetric>('sam_deg');
  const [view,setView] = useState<ProfileView>('compare');
  const [saving,setSaving] = useState(false);
  const [asking,setAsking]=useState(false);
  const [expanded,setExpanded]=useState(false);
  const [exportMessage,setExportMessage] = useState('');
  useEffect(()=>{
    if(!enabled)return;
    let active=true;
    setProfile(undefined);setError('');setMetric('sam_deg');setView('compare');setExportMessage('');setExpanded(false);
    void agent.dataProfile(sessionId,profileId)
      .then(value=>{if(active)setProfile(value);},failure=>{if(active)setError(requestError(failure));});
    return ()=>{active=false;};
  },[enabled,sessionId,profileId,retry,adviceInChat]);
  const analysis=profile?.analysis;
  async function ask(){
    if(!analysis||!onAction||asking||analysis.revision!==activeRevision||bandsDisabled||!enabled)return;
    setAsking(true);
    try{
      await onAction({kind:'data_profile_advice',profile_id:profileId,revision:analysis.revision});
      const next=await agent.dataProfile(sessionId,profileId);
      setProfile(prev=>prev?.profile_id===profileId?next:prev);
    }catch(e){setError(requestError(e));}
    finally{setAsking(false);}
  }
  async function exportHtml() {
    if (!profile || saving) return;
    setSaving(true);
    setExportMessage('');
    try {
      const {save} = await import('@tauri-apps/plugin-dialog');
      const today=new Date();
      const date=[today.getMonth()+1,today.getDate()].map(v=>String(v).padStart(2,'0')).join('');
      const path = await save({
        title:analysis?'保存 A 数据分析报告':'保存数据分布与差异 HTML 报告',
        defaultPath:analysis?`A数据分析报告-${date}01.html`:`data-profile-${profileId.slice(0,8)}.html`,
        filters:[{name:'HTML',extensions:['html']}],
      });
      if (!path) return;
      const saved = await agent.dataProfileExport(sessionId, profileId, path);
      setExportMessage(saved.saved
        ? '报告已保存，可用浏览器离线查看。'
        : '未保存文件。');
    } catch (e) {
      setExportMessage(e && typeof e === 'object' && 'detail' in e ? String(e.detail) : '导出 HTML 报告失败，请换一个新文件名后重试。');
    } finally {
      setSaving(false);
    }
  }
  return <section className="draft-review data-profile" aria-label="数据体检">
    <div className="profile-head">
      <h3>{analysis?'A 数据分析报告':'数据体检'}</h3>
      {profile&&<button type="button" data-chat-step={analysis?'report-a':undefined} data-chat-id={profileId} disabled={!enabled||saving||asking} onClick={()=>void exportHtml()}>
        {saving?'正在导出…':analysis?'保存报告':'导出 HTML 报告'}
      </button>}
    </div>
    {exportMessage&&<p role="status" className="profile-note">{exportMessage}</p>}
    {error&&<p role="alert">{error} <button type="button" disabled={!enabled} onClick={()=>setRetry(retry+1)}>重试</button></p>}
    {!profile&&!error&&<p role="status">{enabled?'正在读取体检结果…':'等待本机引擎恢复。'}</p>}
    {profile&&analysis&&<>
      <AnalysisBrief profile={profile} adviceInChat={adviceInChat}/>
      {!profile.ai_advice&&onAction&&analysis.revision===activeRevision&&<div className="work-actions">
        <button type="button" className="draft-primary" disabled={!enabled||bandsDisabled||asking} onClick={()=>void ask()}>
          {asking?'正在解读…':'请 AI 解读'}</button>
        <small>仅发送训练集匿名统计</small>
      </div>}
      <details className="draft-details" onToggle={e=>setExpanded(e.currentTarget.open)}>
        <summary>查看质量、光谱与类别差异</summary>
        {expanded&&<Projection profile={profile}/>}
      </details>
    </>}
    {profile&&(!analysis||expanded)&&<>
      <ProfileDetails onAction={onAction} bandsDisabled={!enabled||bandsDisabled} profile={profile} metric={metric} onSelectMetric={setMetric} view={view} onView={setView}/>
      {profile.plots.filter(name=>!profile.preprocessing_comparison?.available || view==='compare' ||
        name.startsWith('processed_')===(view==='processed')).map(name=>
        <ProfilePlot key={name} name={name} sessionId={sessionId} profileId={profileId} enabled={enabled}/>)}
    </>}
  </section>;
}
