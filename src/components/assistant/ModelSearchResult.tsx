import type {StudyCandidate,StudyResult} from './api';
import {accuracyGap,compatibleCandidates} from './study-ranking';
import type {SendAction} from './ui-actions';

const names={plsda:'PLS-DA',lda:'收缩 LDA',rf:'随机森林',plsr:'PLS 回归',rfr:'随机森林回归',svm:'SVM',svr:'SVR',cnn1d:'1D-CNN'};
const number=(value?:number)=>value!=null&&Number.isFinite(value)?Number(value.toPrecision(3)).toString():'—';
const name=(row:StudyCandidate)=>row.model_kind?names[row.model_kind]:row.model_label??'模型';

export function recommendation(result:StudyResult){
  const id=result.recommended??result.best;
  return compatibleCandidates(result).find(row=>row.id===id&&!row.error&&!row.error_code&&
    Number.isFinite(result.task_type==='regression'?row.cv_rmse:row.cv_f1));
}

export function modelLeaders(result:StudyResult){
  // The service has already ranked valid candidates, including its tie breakers.
  const groups=new Map<string,StudyCandidate>();
  for(const row of compatibleCandidates(result)){
    if(row.error||row.error_code||!row.model_kind||groups.has(row.model_kind))continue;
    if(Number.isFinite(result.task_type==='regression'?row.cv_rmse:row.cv_f1))groups.set(row.model_kind,row);
  }
  return [...groups.values()];
}

export default function ModelSearchResult({result,variant,send,enabled,onView}:{
  result:StudyResult;variant:string;send:SendAction;enabled:boolean;onView:()=>void;
}){
  const pick=recommendation(result);
  const regression=result.task_type==='regression';
  const leaders=modelLeaders(result);
  const all=compatibleCandidates(result);
  const failed=all.filter(row=>row.error||row.error_code).length;
  const prep=(row:StudyCandidate)=>row.preprocessing.length?variant:'原谱';
  const gap=pick&&!regression?accuracyGap(pick):null;
  const sample=result.evaluation_target==='sample';
  const score=regression?'RMSE':sample?'实物 F1':'宏平均 F1';
  return <section className="experiment-task-card profile-comparison model-results" aria-label="建模与寻优结果">
    {pick?<><strong>{gap?.highlight?'建议先核对':'建议采用'} {name(pick)} · {prep(pick)}{pick.n_components!=null?' · '+pick.n_components+' 个潜变量':''}</strong>
      <p>{regression?(pick.id===result.best?'验证误差最低。':'误差在最优模型的一个标准误以内，优先选更简单的方案。'):
        sample?'按实物合并预测，以宏平均 F1 排序。':'按宏平均 F1 排序，各类别同等重要。'}</p></>:
      <p role="alert">没有可采用的推荐，查看候选明细后再调整方案。</p>}
    <p>训练集 {result.folds} 折验证 · {result.samples.toLocaleString('zh-CN')} 条光谱 · 测试集未参与寻优</p>
    {leaders.length>0&&<div className="experiment-table"><table>
      <caption>每种模型的最佳组合</caption>
      <thead><tr><th>模型</th><th>预处理</th><th>{score}</th><th>{regression?'MAE':'准确率'}</th></tr></thead>
      <tbody>{leaders.map(row=><tr key={row.id} aria-current={row.id===pick?.id}>
        <th scope="row">{name(row)}{row.n_components!=null&&<small>{row.n_components} 个潜变量</small>}</th>
        <td>{prep(row)}</td>
        <td>{regression?number(row.cv_rmse):row.cv_f1?.toFixed(3)}</td>
        <td>{regression?number(row.cv_mae):row.cv_accuracy==null?'—':(100*row.cv_accuracy).toFixed(1)+'%'}</td>
      </tr>)}</tbody></table></div>}
    {pick&&regression&&pick.id!==result.best&&<p>推荐组合的 RMSE 为 {number(pick.cv_rmse)}，MAE 为 {number(pick.cv_mae)}。</p>}
    {pick&&!sample&&<p className="model-caution">{score} 的折间标准差为 {number(regression?pick.cv_rmse_sd:pick.cv_f1_sd)}。
      {gap?.highlight?'训练准确率比验证高 '+gap.text.replace('+','')+' 个百分点，需留意过拟合。':'仍需用留出数据评价。'}</p>}
    {result.component_upper_reached&&<p>最佳潜变量数已到搜索上限，可在对话中扩大范围。</p>}
    {failed>0&&<p role="status">{failed} 个候选未完成验证，未参与排名。</p>}
    <div className="work-actions">
      {pick&&<button className="draft-primary" disabled={!enabled}
        onClick={()=>send({kind:'study_adopt',study_id:result.study_id,candidate_id:pick.id})}>采用推荐方案</button>}
      <button onClick={onView}>查看全部候选（{all.length}）</button>
    </div>
    {pick&&enabled&&<small>采用后先核对方案，确认后再正式训练。</small>}
  </section>;
}
