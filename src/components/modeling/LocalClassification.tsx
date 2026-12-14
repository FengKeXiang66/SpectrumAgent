import { useEffect, useRef, useState } from 'react';
import { displayName, type DatasetReference } from '../datasets/types';
import type { CurrentMember } from '../preprocess/current';
import { modeling, type PreflightResult } from './api';
import { classificationPlan } from './checks';
import { failureMessage } from './chart';

export default function LocalClassification({ members, records, onOpenResults, disabled, onBusy }: {
  disabled: boolean; onBusy(busy: boolean): void;
  members: CurrentMember[]; records: DatasetReference[]; onOpenResults(id: string): void;
}) {
  const [folds, setFolds] = useState(3);
  const [physical, setPhysical] = useState(false);
  const [groups, setGroups] = useState<Record<string, string>>({});
  const [protocol, setProtocol] = useState<'nested_group_cv' | 'exploratory_group_cv'>('nested_group_cv');
  const [check, setCheck] = useState<{ key: string; result: PreflightResult }>();
  const [busy, setBusy] = useState('');
  const [error, setError] = useState('');
  const [completed, setCompleted] = useState('');
  const active = useRef(true);
  useEffect(() => { active.current = true; return () => { active.current = false; }; }, []);
  const plan = classificationPlan(members, folds, groups, physical, protocol);
  const key = JSON.stringify(plan);
  const result = check?.key === key ? check.result : undefined;
  const passed = result?.status === 'succeeded' && result.leak_report.passed;
  const names = new Map(records.map(row => [row.id, displayName(row)]));
  const execute = async (train: boolean) => {
    if (busy || typeof plan === 'string' || (train && !passed)) return;
    onBusy(true);
    setBusy(train ? '正在训练，可在任务中心查看进度。' : '正在核对配方、波长轴、分组和类别…');
    setError(''); setCompleted('');
    try {
      if (!train) {
        setCheck(undefined);
        const response = await modeling.preflight(plan);
        if (active.current) setCheck({ key, result: response });
      } else {
        const response = await modeling.train({ ...plan, split_strategy: 'none', confidence_threshold: 0 });
        if (response.status !== 'succeeded') throw new Error(failureMessage(response.error));
        if (active.current) setCompleted(response.run_id);
      }
    } catch (failure) { setError(failureMessage(failure)); }
    finally { setBusy(''); onBusy(false); }
  };
  return <fieldset disabled={!!busy || disabled}><legend>本地分类训练</legend>
    <p>使用已选样品和当前配方，无需模型密钥。各折只在训练侧拟合预处理。</p>
    <label>评价方式<select value={protocol} onChange={e => setProtocol(e.target.value as typeof protocol)}>
      <option value="nested_group_cv">嵌套分组交叉验证</option>
      <option value="exploratory_group_cv">探索性分组交叉验证</option>
    </select></label>
    <label>外层折数<input type="number" min={2} step={1} value={folds} onChange={e => setFolds(Number(e.target.value))} /></label>
    <label><input type="checkbox" checked={physical} onChange={e => setPhysical(e.target.checked)} />按实物样品编号分组</label>
    {physical ? members.map(row => <label key={row.cube_id}>{names.get(row.cube_id)}
      <input value={groups[row.cube_id] ?? ''} placeholder="实物样品编号"
        onChange={e => setGroups({ ...groups, [row.cube_id]: e.target.value })} /></label>)
      : <p>默认每张图像为一组。同一实物拍摄多张图时，请按实物编号分组，避免同一样品同时进入训练和验证。</p>}
    <p>这里报告交叉验证成绩。独立测试需另留未参与训练和选优的样品。</p>
    {typeof plan === 'string' && <p role="status">{plan}</p>}
    <button disabled={typeof plan === 'string'} onClick={() => void execute(false)}>训练前检查</button>
    {result && <div role="status">
      <p>{passed ? '检查通过' : '检查未通过'} · {result.n_samples} 个有效像素 · {result.n_features} 个输入特征</p>
      {!passed && <p>重复内容 {result.leak_report.duplicate_content?.duplicate_count ?? '未知'}，近重复光谱 {result.leak_report.near_duplicate_spectra?.pair_count ?? '未知'} 对，跨折分组冲突 {result.leak_report.group_cross_fold?.violation_count ?? '未知'}。请核对样品后重新检查。</p>}
      {result.leak_report.near_duplicate_spectra?.pairs.slice(0, 10).map(pair =>
        <p key={pair.cube_ids.join('-')}>{pair.cube_ids.map(id => names.get(id) ?? id).join(' 与 ')} · 相似度 {pair.similarity.toFixed(5)}</p>)}
      {result.leak_report.class_support?.warnings.map((item, index) => <p key={index}>{item}</p>)}
    </div>}
    <button className="modeling-primary" disabled={!passed} onClick={() => void execute(true)}>开始 PLS-DA 训练</button>
    {busy && <p role="status">{busy}</p>}
    {error && <p role="alert">{error}</p>}
    {completed && <button onClick={() => onOpenResults(completed)}>查看刚完成的分类结果</button>}
  </fieldset>;
}
