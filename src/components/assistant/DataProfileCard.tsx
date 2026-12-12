import {useEffect,useState} from 'react';
import {agent,type DataProfile,type DataProfileDistance,type DataProfileMetric,type DataProfilePlotName} from './api';
import {requestError} from './sse';

const metricLabels = {sam_deg:'光谱角 SAM (°)',cosine:'余弦距离',euclidean:'欧氏距离'} as const;
const metrics = Object.keys(metricLabels) as DataProfileMetric[];
const plotLabels = {'mean_curves.png':'各类均值光谱与标准差','band_separability.png':'逐波段可分性（ANOVA F）'} as const;
const sources = {project_csv:'项目 CSV',workspace_annotations:'已保存 ENVI 标注',active_draft:'当前草稿训练侧'} as const;
const number = (value:number|null) => value === null ? '—' : Number(value.toPrecision(5)).toLocaleString('zh-CN',{maximumSignificantDigits:5});
type Props = {sessionId:string;profileId:string;enabled:boolean};

export function ProfileMetricButtons({metric,select,available}:{metric:DataProfileMetric;select:(value:DataProfileMetric)=>void;available:DataProfileMetric[]}) {
  return <div className="work-actions" role="group" aria-label="距离指标">
    {available.map(value=><button type="button" key={value} aria-pressed={value===metric}
      onClick={()=>select(value)}>{metricLabels[value]}</button>)}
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

export function ProfileDetails({profile,metric,onSelectMetric}:{profile:DataProfile;metric:DataProfileMetric;onSelectMetric?:(value:DataProfileMetric)=>void}) {
  const {quality,wavelength_range_nm:range}=profile;
  const stat = profile.distances[metric];
  const available = metrics.filter(key => !!profile.distances[key]);
  return <>
    <p><strong>{profile.source_name}</strong> · {sources[profile.source_kind]}</p>
    <p>{profile.source_note}</p>
    <p>有效观测 {profile.valid_count.toLocaleString()} / {profile.total_count.toLocaleString()} · {profile.feature_count} 个特征
      {range ? ' · '+range.map(number).join('–')+' nm' : ' · 按特征序号显示'}</p>
    <p>{profile.sg_ready ? '波长等距，可继续核对 SG 窗口等参数。'
      : range && profile.equidistant===false ? '波长非等距，须先对齐等距网格再做 SG。' : '波长轴或波段数暂不满足直接做 SG 的条件。'}</p>
    <p className="profile-note">{profile.notice}。</p>
    {profile.sampled&&<p className="profile-note">距离、曲线与 F 值按类无放回抽样，每类最多 {profile.cap_per_class.toLocaleString()} 条，随机种子 {profile.seed}。</p>}
    {profile.imbalanced&&<p className="draft-unapplied">样本分布不平衡，最多类约为最少类的 {number(profile.imbalance_ratio)} 倍。</p>}
    <p>含 NaN {quality.nan_rows} 行 · 含 Inf {quality.inf_rows} 行 · 零方差 {quality.zero_variance_rows} 行
      {' · '}全零 {quality.all_zero_rows} 行 · 零或极小范数 {quality.small_norm_rows} 行（距离计算跳过）</p>
    {profile.classes.length>0&&<div className="spectral-preview"><table>
      <caption>观测分布</caption><thead><tr><th scope="col">类别</th><th scope="col">观测数</th>
        <th scope="col">占比</th><th scope="col">入选／有效</th></tr></thead>
      <tbody>{profile.classes.map(row=><tr key={row.name}><th scope="row">{row.name}</th><td>{row.count}</td>
        <td>{(row.fraction*100).toFixed(1)}%</td><td>{row.selected_count} / {row.valid_count}</td></tr>)}</tbody>
    </table></div>}
    {profile.distance_note&&<p>{profile.distance_note}</p>}
    {available.length > 0 && onSelectMetric && <ProfileMetricButtons metric={metric} select={onSelectMetric} available={available}/>}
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
    {profile.band_note&&<p>{profile.band_note}</p>}
    {!!profile.top_bands.length&&<section><h4>Top 差异波段</h4>
      <ol className="profile-bands">{profile.top_bands.map(row=><li key={row.band}>
        {range ? number(row.position)+' nm' : '特征 '+row.band} · F {number(row.score)}</li>)}</ol>
      {profile.high_score_ranges.some(row=>row.first_band!==row.last_band)&&<p>相邻高分区间 · {
        profile.high_score_ranges.filter(row=>row.first_band!==row.last_band)
          .map(row=>number(row.start)+'–'+number(row.stop)+(range?' nm':'')).join('、')}</p>}
    </section>}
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

export default function DataProfileCard({sessionId,profileId,enabled}:Props) {
  const [profile,setProfile] = useState<DataProfile>();
  const [error,setError] = useState('');
  const [retry,setRetry] = useState(0);
  const [metric,setMetric] = useState<DataProfileMetric>('sam_deg');
  useEffect(()=>{
    if(!enabled)return;
    let active=true;
    setProfile(undefined);setError('');setMetric('sam_deg');
    void agent.dataProfile(sessionId,profileId)
      .then(value=>{if(active)setProfile(value);},failure=>{if(active)setError(requestError(failure));});
    return ()=>{active=false;};
  },[enabled,sessionId,profileId,retry]);
  return <section className="draft-review data-profile" aria-label="数据体检">
    <h3>数据体检</h3>
    {error&&<p role="alert">{error} <button type="button" disabled={!enabled} onClick={()=>setRetry(retry+1)}>重试</button></p>}
    {!profile&&!error&&<p role="status">{enabled?'正在读取体检结果…':'等待本机引擎恢复。'}</p>}
    {profile&&<>
      <ProfileDetails profile={profile} metric={metric} onSelectMetric={setMetric}/>
      {profile.plots.map(name=><ProfilePlot key={name} name={name} sessionId={sessionId} profileId={profileId} enabled={enabled}/>)}
    </>}
  </section>;
}
