import type {SearchReport} from './csv-modeling-api';
import {chainLabel} from './csv-search';
import {extractionValue} from './extraction-api';

export default function CsvSearchResults({report}:{report:SearchReport}){
 const best=report.candidates.find(c=>c.id===report.best);
 return <section aria-label="CSV 自动寻优结果">
  <h4>自动寻优 · 候选方案比较</h4>
  <p>共 {report.candidates.length} 个候选，{report.folds.length} 折交叉验证。按{report.metric==='macro_f1'?'验证折 Macro-F1 最高':'验证折 RMSE 最低'}选择；测试集不参与选优。</p>
  {best&&<p><strong>最佳候选 {best.id+1}</strong>：{chainLabel(best.preprocessing)} · {best.model_parameters.model.toUpperCase()}，验证分数 {best.score?.toPrecision(6)}。</p>}
  <p>选定后在完整训练集重新拟合，最终测试评价见下表。最佳预处理链已随模型保存，原 CSV 保留原值。</p>
  <div className="spectral-preview"><table><caption>训练集内候选评分</caption><thead><tr>{['候选','预处理','模型参数','CV '+report.metric,'状态'].map(v=><th key={v}>{v}</th>)}</tr></thead>
   <tbody>{report.candidates.map(c=><tr key={c.id} data-best={c.id===report.best}><td>{c.id+1}{c.id===report.best?'（最佳）':''}</td><td>{chainLabel(c.preprocessing)}</td><td>{extractionValue(c.model_parameters)}</td><td>{c.score?.toPrecision(6)??'无'}</td><td>{c.error?'失败':'有效'}</td></tr>)}</tbody></table></div>
  {report.candidates.some(c=>c.error||c.warnings.length>0)&&<details><summary>候选失败原因与数值提示</summary>{report.candidates.filter(c=>c.error||c.warnings.length>0).map(c=><p key={c.id}>候选 {c.id+1}：{c.error?extractionValue(c.error):''} {c.warnings.join('；')}</p>)}</details>}
 </section>;
}
