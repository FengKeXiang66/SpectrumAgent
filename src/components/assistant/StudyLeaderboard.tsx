import type { SendAction } from './ui-actions';
import { useState } from 'react';
import type { StudyCandidate, StudyResult } from './api';
import { candidatePage, candidatePageSize, compatibleCandidates, filterCandidates, modelLabel, hasPrecisionRecall, sortCandidates, type CandidateSortKey } from './study-ranking';
import { sampleReasons } from './sample-evaluation-form';
import { accuracyGap } from './study-ranking';
export { candidateCommand, topCandidates } from './study-ranking';
export const pct = (value?:number|null) => value==null?'—':(value*100).toFixed(2)+'%';

export function StudyProtocol({result}:{result:StudyResult}) {
  const sample=result.evaluation_target==='sample';
  const fixed=result.scoring==='pooled_oof_sample_macro_f1_fixed_cohort_v2';
  const total=result.candidates.find(row=>row.sample_oof)?.sample_oof?.total;
  if(!sample)return <div className="study-protocol" aria-label="Study评价口径">
    <p><strong>交叉验证（CV）</strong>只使用训练集，每折用未参与本折拟合的数据验证。这里不包含留出测试集成绩。</p>
    <details><summary>怎么看排名、波动和泛化差距？</summary>
      <p>默认按各验证折的 Macro-F1 均值排名。± 表示折间样本标准差，反映不同折之间的波动。</p>
      <p>泛化差距 = 训练折平均准确率 − 验证折平均准确率，单位为百分点。差距达到 10 个百分点时突出显示，仅供排查，不参与排名，也不能单独判定过拟合。</p>
      <p>按观测评分，不能换算为实物级排名。缺少评价单位的历史记录按观测展示。</p>
      <small>evaluation_target: pixel · {result.scoring??'fold_mean_macro_f1'}</small>
    </details>
  </div>;
  return <div aria-label="Study评价口径"><p><strong>evaluation_target: {sample?'sample · 实物':'pixel · 观测'}</strong> · {result.scoring??'fold_mean_macro_f1'}</p>
    <p><strong>本次训练实物 n={total??result.group_count}</strong>；{fixed?'所有候选使用相同评价总体，平票保留并计识别失败。':'每个候选另列实际纳入数。'}实物 pooled OOF Macro-F1 为主排序，观测 pooled OOF 排名只作对照；不混排两种评价单位。</p>
      <p>实物定义 {result.sample_evaluation?.mode??'未记录'}；有效观测阈值 N={result.sample_evaluation?.minimum_valid??'未记录'}，作用于质量筛选／抽样后保存的观测，不等于全部前景像元。真值须唯一；合并所有视图保存的观测后投票，{fixed?'平票不猜类别，计入真值类别的漏判。':'平票排除。'}</p>
      <p>折间均值与标准差仅作辅助，不是 pooled OOF 的误差条。小样本下名次差异不代表显著优劣。{fixed?'真值冲突和观测不足统一排除；平票不会缩小评价总体。':'真值冲突、平票、观测不足的排除可能使候选覆盖率不同，请一起核对纳入数。'}</p>
      <p>任一验证折排除后缺某类实物：sample_metric_undefined，候选不进入实物排名，不降级为观测评分。{result.ranking_status==='sample_metric_undefined'?'本次没有可采用的实物候选。':''}</p>
  </div>;
}

export function StudyCandidateDetails({row,classes={}}:{row:StudyCandidate;classes?:Record<string,string>}) {
  if(!row.sample_oof)return null;
  const result=row.sample_oof;
  const label=(id:number|null)=>id==null?'无唯一类别':classes[String(id)]??id;
  return <details><summary>候选 {row.id} · 逐实物 OOF 与各折诊断记录</summary>
    <p>观测排名 {row.pixel_rank??'—'} → 实物排名 {row.sample_rank??'无效'}；{row.rank_change==null?'未进入实物排名':row.rank_change>0?`提升 ${row.rank_change} 名`:row.rank_change<0?`下降 ${-row.rank_change} 名`:'名次相同'}。</p>
    <p>观测 OOF F1 {pct(row.pixel_oof_f1)} · 实物 OOF F1 {pct(row.cv_f1)} · 纳入 {result.included} / {result.total}；训练折观测拟合 F1 {pct(row.train_f1)}。</p>
    <p>排除原因（可重叠）：{Object.entries(result.exclusion_counts).map(([key,n])=>`${sampleReasons[key]??key} ${n}`).join('；')||'无'}。</p>
    {result.tie_policy==='count_as_error'&&<p>纳入评价的预测平票 {result.failure_counts?.tie??0} 个，均计识别失败；预测类别留空。</p>}
    <div className="experiment-table"><table><caption>保存的逐实物 OOF 预测（类别编号沿用训练配置）</caption><thead><tr><th>实物</th><th>图数</th><th>有效观测</th><th>真值</th><th>预测</th><th>投票计数</th><th>判对／排除原因</th></tr></thead><tbody>
      {result.rows.map(item=><tr key={item.sample_id}><th title={item.sample_id}>{item.display_id}</th><td>{item.image_count}</td><td>{item.valid}</td><td>{item.truth==null?Object.entries(item.truth_counts).map(([id,n])=>`${classes[id]??id}: ${n}`).join('；')||'无真值':label(item.truth)}</td><td>{label(item.prediction)}</td>
        <td>{Object.entries(item.votes).map(([id,n])=>`${classes[id]??id}: ${n}`).join('；')}</td><td>{item.correct==null?item.reasons.map(key=>sampleReasons[key]??key).join('；'):item.correct?'是':`否${item.reasons.length?'（'+item.reasons.map(key=>sampleReasons[key]??key).join('；')+'）':''}`}</td></tr>)}
    </tbody></table></div>
    {row.sample_folds?.map(fold=><div key={fold.fold}><p>第 {fold.fold} 折：纳入 {fold.included} / {fold.total} · {fold.defined?'指标可定义':`sample_metric_undefined · 缺少类别 ${fold.missing_classes.map(label).join('、')}`} · F1 {pct(fold.metrics?.macro_f1)}。</p>
      {fold.rows.filter(item=>item.status!=='included'||item.reasons.length>0).map(item=><p key={item.sample_id}>{item.display_id}：{item.reasons.map(key=>sampleReasons[key]??key).join('；')}（有效观测 {item.valid}；{item.correct===false?'计识别失败':'未计入'}）</p>)}
    </div>)}
    {result.metrics&&<details><summary>OOF实物混淆矩阵与每类指标</summary><pre>{JSON.stringify(result.metrics,null,2)}</pre></details>}
  </details>;
}

export function CandidateSort({value,onChange,rows}:{value:CandidateSortKey;onChange:(key:CandidateSortKey)=>void;rows:StudyCandidate[]}) {
  const available=hasPrecisionRecall(rows);
  return <div><label>排序方式 <select value={value} onChange={event=>onChange(event.target.value as CandidateSortKey)}>
    <option value="balanced">均衡（Macro-F1 · 默认）</option>
    <option value="precision" disabled={!available}>精确率优先（Macro-P · 少误报）</option>
    <option value="recall" disabled={!available}>召回率优先（Macro-R · 少漏检）</option>
  </select></label>
    {!available&&rows.some(row=>!row.error&&Number.isFinite(row.cv_f1))&&<small>该历史寻优未保存精确率与召回率，新寻优将自动支持</small>}
    {value!=='balanced'&&<small>当前按{value==='precision'?'精确率':'召回率'}查看排序，不改变原寻优最高分标记</small>}
  </div>;
}

function validationCell(mean?:number,sd?:number) {
  return <td>{pct(mean)}{mean!=null&&sd!=null&&<small>± {pct(sd)}</small>}</td>;
}

export function CandidateTable({rows,result,title,enabled=false,adopt,sortKey}:{sortKey:CandidateSortKey;rows:StudyCandidate[];result:StudyResult;
  title:string;enabled?:boolean;adopt?:(row:StudyCandidate)=>void}) {
  const arrow=(key:CandidateSortKey)=>key===sortKey?' ↓':'';
  rows=rows.filter(row=>(row.evaluation_target??'pixel')===(result.evaluation_target??'pixel'));
  if(result.evaluation_target==='sample')return <>
    <div className="experiment-table"><table><caption>{title} · 实物 pooled OOF 主排名（折间波动仅辅助）</caption><thead><tr><th>候选</th><th>预处理</th><th>模型 / 参数</th><th>实物 OOF Macro-F1{arrow('balanced')}</th><th>实物 OOF 精确率{arrow('precision')}</th><th>实物 OOF 召回率{arrow('recall')}</th><th>实物 OOF 准确率</th><th>实物纳入／总数</th><th>观测 OOF F1</th><th>观测／实物排名</th><th>折 F1 均值 ± SD（辅助）</th><th>{adopt?'操作':'状态'}</th></tr></thead><tbody>
      {rows.map(row=><tr key={row.id} className={row.id===result.best?'study-recommendation':undefined}><th>{row.id}{row.id===result.best&&<small>OOF 最高分</small>}</th><td>{row.name}</td><td>{modelLabel(row)}</td><td>{pct(row.cv_f1)}</td><td>{pct(row.cv_precision)}</td><td>{pct(row.cv_recall)}</td><td>{pct(row.cv_accuracy)}</td>
        <td>{row.sample_oof?`${row.sample_oof.included} / ${row.sample_oof.total}`:'—'}</td><td>{pct(row.pixel_oof_f1)}</td><td>{row.pixel_rank??'—'}／{row.sample_rank??'无效'}</td><td>{pct(row.fold_f1_mean)} ± {pct(row.fold_f1_sd)}</td>
        <td>{row.error?<span role="status">{row.error}</span>:adopt?<button disabled={!enabled||row.cv_f1===undefined} onClick={()=>adopt(row)}>采用</button>:'有效'}</td></tr>)}
    </tbody></table></div>{rows.map(row=><StudyCandidateDetails key={row.id} row={row} classes={result.classes}/>)}</>;
  return <div className="experiment-table study-comparison"><table><caption>{title} · 折间均值 ± 标准差</caption>
    <thead><tr><th rowSpan={2}>候选</th><th rowSpan={2}>预处理</th><th rowSpan={2}>模型 / 参数</th>
      <th colSpan={4} scope="colgroup">交叉验证表现（主要参考）</th>
      <th colSpan={3} scope="colgroup">训练拟合表现（辅助参考）</th>{adopt&&<th rowSpan={2}>操作</th>}</tr>
      <tr><th>CV Macro-F1{arrow('balanced')}</th><th>CV 精确率{arrow('precision')}</th><th>CV 召回率{arrow('recall')}</th><th>CV 准确率</th><th>训练 Macro-F1</th><th>训练准确率</th><th>泛化差距<small>百分点</small></th></tr></thead>
    <tbody>{rows.map(row=><tr key={row.id} className={row.id===result.best?'study-recommendation':undefined}>
      <th>{row.id}{row.id===result.best&&<small>最高分</small>}</th>
      <td>{row.name}</td><td>{modelLabel(row)}</td>{row.error?<td colSpan={adopt?8:7}>{row.error}</td>:<>
        {validationCell(row.cv_f1,row.cv_f1_sd)}{validationCell(row.cv_precision,row.cv_precision_sd)}
        {validationCell(row.cv_recall,row.cv_recall_sd)}{validationCell(row.cv_accuracy,row.cv_accuracy_sd)}
        <td>{pct(row.train_f1)}</td><td>{pct(row.train_accuracy)}</td>
        <GapCell row={row}/>
        {adopt&&<td><button disabled={!enabled} onClick={()=>adopt(row)}>采用</button></td>}</>}
    </tr>)}</tbody>
  </table></div>;
}

function GapCell({row}:{row:StudyCandidate}) {
  const gap=accuracyGap(row);
  return <td className={gap?.highlight?'study-gap-alert':''} title="训练准确率减去交叉验证准确率（百分点）">{gap?.text??'—'}</td>;
}

export function RegressionRanking({result,enabled=false,send,limit,readOnly=false}:{result:StudyResult;enabled?:boolean;send?:SendAction;limit?:number;readOnly?:boolean}) {
  const rows=[...result.candidates].sort((a,b)=>(a.cv_rmse??Infinity)-(b.cv_rmse??Infinity));
  const headers=['编号','预处理','模型','CV RMSE ↓ ± SD','R² ↑','MAE ↓','RPD ↑',...(readOnly?[]:['操作'])];
  return <section><h4>回归寻优 · CV RMSE 升序</h4>
    <p>{result.goal} · 训练集内 {result.folds} 折交叉验证</p>
    <p>最低误差 #{result.best} · 1-SE 内最简候选 #{result.recommended}（上限 {result.one_se_threshold?.toFixed(4)}）</p>
    <div className="experiment-table"><table><thead><tr>{headers.map(h=><th key={h}>{h}</th>)}</tr></thead>
    <tbody>{rows.slice(0,limit).map(r=><tr key={r.id}><th>{r.id}</th><td>{r.name}</td><td>{r.model_label}</td>
      {r.error?<td colSpan={readOnly?4:5}>{r.error}</td>:<><td>{r.cv_rmse?.toFixed(4)} ± {r.cv_rmse_sd?.toFixed(4)}</td>
      <td>{r.cv_r2?.toFixed(4)??'—'}</td><td>{r.cv_mae?.toFixed(4)}</td><td>{r.cv_rpd?.toFixed(4)??'—'}</td>
      {!readOnly&&<td><button disabled={!enabled} onClick={()=>send?.({kind:'study_adopt',study_id:result.study_id,candidate_id:r.id})}>
        {r.id===result.recommended?'采用推荐':'采用'}</button></td>}</>}</tr>)}</tbody></table></div></section>;
}

export default function StudyLeaderboard({result,enabled,send}:{result:StudyResult;enabled:boolean;send:SendAction}) {
  const [name,setName] = useState('');
  const [search,setSearch] = useState('');
  const [sort,setSort] = useState<CandidateSortKey>('balanced');
  const [page,setPage] = useState(0);
  const candidates=compatibleCandidates(result);
  const available=hasPrecisionRecall(candidates);
  const sortKey=available?sort:'balanced';
  const rows = sortCandidates(filterCandidates(candidates,name,search),sortKey);
  if(result.task_type==='regression')return <RegressionRanking {...{result,enabled,send}}/>;
  return <section aria-label="完整候选排行榜">
    <h3>候选排行榜</h3>
    <StudyProtocol result={result}/>
    <div className="work-actions">
      <select aria-label="筛选预处理" value={name} onChange={event=>{setName(event.target.value);setPage(0);}}>
        <option value="">全部预处理</option>{[...new Set(candidates.map(row=>row.name))].map(option=><option key={option}>{option}</option>)}
      </select>
      <input aria-label="搜索候选" value={search} placeholder="按编号、预处理或模型搜索"
        onChange={event=>{setSearch(event.target.value);setPage(0);}}/>
      <CandidateSort value={sortKey} rows={candidates} onChange={key=>{setSort(key);setPage(0);}}/>
    </div>
    {rows.length?<CandidateTable sortKey={sortKey} rows={candidatePage(rows,page)} result={result} title="完整候选"
      enabled={enabled} adopt={row=>send({kind:'study_adopt',study_id:result.study_id,candidate_id:row.id})}/>:<p>没有符合条件的候选。</p>}
    <div className="work-actions"><button disabled={!page} onClick={()=>setPage(page-1)}>上一页</button>
      <span>{rows.length?'第 '+(page+1)+' / '+Math.ceil(rows.length/candidatePageSize)+' 页 · '+rows.length+' 条':'0 条'}</span>
      <button disabled={(page+1)*candidatePageSize>=rows.length} onClick={()=>setPage(page+1)}>下一页</button></div>
  </section>;
}
