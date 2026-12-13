import { useEffect, useMemo, useState, useSyncExternalStore } from 'react';
import { annotations } from '../annotation/api.ts';
import type { LabelSchema, Project } from '../annotation/types.ts';
import type { CatalogRecord } from '../datasets/types.ts';
import { displayName } from '../datasets/types.ts';
import { modeling, type ImportResult, type Target } from './api.ts';
import { failureMessage } from './chart.ts';
import { currentWorkspace, type CurrentMember, type CurrentRecipe } from '../preprocess/current';
import { preprocessing } from './localBatch';
import RegistryPanel from './RegistryPanel.tsx';
import LocalClassification from './LocalClassification';
import { regressionCheck } from './checks';
import InferencePanel from './InferencePanel.tsx';
import './modeling.css';
import './modeling-skin.css';

export default function ModelPanel({ records, onOpenResults, onConfigureClassification, onWorkflow }: {
  records: CatalogRecord[]; onOpenResults(run: string): void; onConfigureClassification(): void;
  onWorkflow(members: CurrentMember[]): void;
}) {
  const byId = useMemo(() => new Map(records.map(record => [record.id, record])), [records]);
  const [recipes, setRecipes] = useState<CurrentRecipe[]>([]), [recipeId, setRecipeId] = useState('');
  const prep = useSyncExternalStore(preprocessing.subscribe, preprocessing.snapshot);
  const [classBusy, setClassBusy] = useState(false);
  const [view, setView] = useState<'training' | 'registry' | 'inference'>('training');
  const [task, setTask] = useState<'regression' | 'classification'>('regression');
  const [projects, setProjects] = useState<Project[]>([]), [project, setProject] = useState('');
  const [schemas, setSchemas] = useState<LabelSchema[]>([]), [schema, setSchema] = useState('');
  const [fieldName, setFieldName] = useState(''), [unit, setUnit] = useState('');
  const createField = async () => {
    const name = fieldName.trim();
    if (!name || name.includes('/')) throw new Error('请填写字段名称，名称中不能有斜杠。');
    const created = await annotations.addLabel({ project_id: project,
      schema: { name, tree_path: name, field_type: 'continuous', unit: unit.trim() || null } });
    const fields = await annotations.labels(project);
    setSchemas(fields.filter(field => field.field_type === 'continuous'));
    if (!Array.isArray(created) && 'field_type' in created) setSchema(created.id);
    setFieldName(''); setUnit('');
  };
  const [cube, setCube] = useState(records[0]?.id ?? ''), [value, setValue] = useState('');
  const [targets, setTargets] = useState<Target[]>([]), [csv, setCSV] = useState(''), [imported, setImported] = useState<ImportResult | null>(null);
  const [members, setMembers] = useState<CurrentMember[]>([]), [selected, setSelected] = useState<Record<string,boolean>>({});
  const [strategy, setStrategy] = useState<'kfold' | 'loo'>('kfold'), [folds, setFolds] = useState(5), [ratio, setRatio] = useState(1 / 3), [lv, setLV] = useState('');
  const [busy, setBusy] = useState(false), [error, setError] = useState(''), [message, setMessage] = useState('');
  const work = async (action: () => Promise<void>) => {
    setBusy(true); setError('');
    try { await action(); } catch (failure) { setError(failureMessage(failure)); }
    finally { setBusy(false); }
  };
  useEffect(() => {
    let live = true;
    void Promise.all([annotations.projects(), currentWorkspace.state()]).then(([projects, state]) => {
      if (live) {
        setProjects(projects); setProject(projects[0]?.id ?? '');
        setMembers(state.members.filter(row => byId.has(row.cube_id)));
        setRecipes(state.recipes);
        setSelected(old => Object.fromEntries(records.map(row => [row.id, old[row.id] ?? true])));
      }
    }).catch(failure => { if (live) setError(failureMessage(failure)); });
    return () => { live = false; };
  }, [records, byId]);
  useEffect(() => {
    if (!project) return;
    let live = true;
    setSchema(''); setSchemas([]); setTargets([]);
    void Promise.all([annotations.labels(project), modeling.targets(project)]).then(([fields, values]) => {
      if (live) { setSchemas(fields.filter(field => field.field_type === 'continuous')); setTargets(values); }
    }).catch(failure => { if (live) setError(JSON.stringify(failure)); });
    return () => { live = false; };
  }, [project]);
  const importCSV = async (overwrite: boolean) => { setImported(await modeling.importCSV(project, csv, overwrite)); setTargets(await modeling.targets(project)); };
  const selectedMembers = members.filter(member => selected[member.cube_id]);
  const recipe = recipes.find(item => item.id === recipeId);
  const refresh = async () => {
    const state = await currentWorkspace.state();
    setMembers(state.members.filter(row => byId.has(row.cube_id)));
    setRecipes(state.recipes);
    onWorkflow(state.members);
  };
  const prepare = async () => {
    if (!recipe) return;
    const pending = selectedMembers.map(row => ({ id: row.cube_id, name: byId.get(row.cube_id)!.display_name }));
    await preprocessing.start(pending, async id => {
      const bands = byId.get(id)!.shape[2];
      if (recipe.pipeline.steps[0]?.op === 'snv' && recipe.code === 'plastic-snv-sg1'
          && Number(recipe.pipeline.steps[1]?.params.window) > bands)
        throw new Error(`本图只有 ${bands} 个波段，少于平滑窗口，请改用合适的配方。`);
      try {
        const run = await currentWorkspace.process(id, recipe.id);
        if (run.status !== 'succeeded') throw new Error(run.error?.detail || '预处理未成功');
        return run.id;
      } catch (failure) { throw new Error(failureMessage(failure)); }
    });
    await refresh();
  };
  const runIds = selectedMembers.every(member => member.run_id) ? selectedMembers.map(member => member.run_id!) : [];
  const measured = new Set(targets.filter(row => row.schema_id === schema).map(row => row.cube_id));
  const usable = selectedMembers.filter(row => row.run_id && measured.has(row.cube_id)).length;
  const problem = !schema ? '请选择连续字段。' : runIds.length !== selectedMembers.length ? '请先完成所选样品的预处理，或取消勾选未就绪样品。'
    : regressionCheck(usable, ratio, strategy, folds, lv);
  if (view === 'registry') return <RegistryPanel onClose={() => setView('training')} />;
  if (view === 'inference') return <InferencePanel records={records} onClose={() => setView('training')} />;
  return <section className="model-panel ui-page" aria-label={task === 'regression' ? 'PLS 回归工作台' : 'PLS-DA 分类工作台'}>
    <header className="md-page-head"><div><h2>建模训练</h2>
      <p className="md-subtitle">使用当前项目的处理结果在本机训练，也可通过对话配置分类寻优。</p></div>
      <span className="md-head-task">当前任务：{task === 'regression' ? 'PLS 回归' : 'PLS-DA 分类'}</span></header>
    <p role="status">{message}</p>{error && <pre role="alert">{error}</pre>}
    <div className="md-workbench">
    <div className="md-col-left">
    <section className="md-task-card"><h3>任务</h3>
      <nav aria-label="建模任务" className="md-seg"><button disabled={busy || classBusy} aria-pressed={task === 'classification'} onClick={() => setTask('classification')}>PLS-DA 分类</button><button disabled={busy || classBusy} aria-pressed={task === 'regression'} onClick={() => setTask('regression')}>PLS 回归</button></nav>
      <dl className="md-task-fields">
        <div><dt>当前样品</dt><dd>{selectedMembers.length} 个</dd></div>
        <div><dt>标签来源</dt><dd>{task === 'regression' ? '连续量测量值' : '已保存区域标注'}</dd></div>
        <div><dt>预处理</dt><dd>{selectedMembers.filter(row => row.run_id).length} 项就绪</dd></div>
      </dl>
    </section>
    {task === 'classification' ? <section><h3>分类训练</h3><p>保存区域标注后，在右侧选择样品和配方，完成预处理即可在本机检查并训练。需要比较多个方案或另留测试集时，可使用对话。</p><button disabled={busy || classBusy} onClick={onConfigureClassification}>在对话中配置寻优与训练</button></section> : <>
    <fieldset disabled={busy}><legend>样品连续量</legend>
      <label>项目<select value={project} onChange={e => setProject(e.target.value)}>{projects.map(row => <option key={row.id} value={row.id}>{row.name}</option>)}</select></label>
      <label>连续字段<select value={schema} onChange={e => setSchema(e.target.value)}><option value="">请选择</option>{schemas.map(row => <option key={row.id} value={row.id}>{row.tree_path}{row.unit ? ` (${row.unit})` : ''}</option>)}</select></label>
      <details open={!schemas.length}><summary>新建连续字段</summary>
        <label>字段名称<input value={fieldName} placeholder="例如，含水量" onChange={e => setFieldName(e.target.value)} /></label>
        <label>单位（可选）<input value={unit} placeholder="例如，%" onChange={e => setUnit(e.target.value)} /></label>
        <button disabled={!project || !fieldName.trim()} onClick={() => void work(createField)}>创建并选用</button>
      </details>
      <label>样品<select value={cube} onChange={e => setCube(e.target.value)}>{records.map(row => <option key={row.id} value={row.id}>{displayName(row)}</option>)}</select></label>
      <label>测量值<input type="number" step="any" value={value} onChange={e => setValue(e.target.value)} /></label>
      <button disabled={!schema || !cube || !value.trim()} onClick={() => void work(async () => { await modeling.put(cube, schema, Number(value)); setTargets(await modeling.targets(project)); setMessage('已保存样品测量值。'); })}>保存测量值</button>
      <details><summary>已保存 {targets.length} 条</summary><ul>{targets.map(row => <li key={row.cube_id + row.schema_id}>{records.filter(record => record.id === row.cube_id).map(displayName)[0] ?? row.cube_id} · {row.tree_path}：{row.value}（{row.source === 'annotation' ? '手填' : '导入'}）</li>)}</ul></details>
      <p>CSV 表头：cube_name,schema,value；字段优先填完整路径，也可填项目内唯一名称。样品名称须唯一关联。</p>
      <input aria-label="选择连续量 CSV" type="file" accept=".csv,text/csv" onChange={e => { const file = e.target.files?.[0]; if (file) void work(async () => { if (file.size > 2 * 1024 * 1024) throw new Error('CSV 须小于 2 MiB'); setCSV(await file.text()); setImported(null); }); }} />
      <button disabled={!csv || !project} onClick={() => void work(() => importCSV(false))}>导入 CSV</button>
      {imported && <div><p>本次导入 {imported.imported} 条；未关联 {imported.unmatched.length} 条；待确认 {imported.pending_confirmation.length} 条；字段或值错误 {imported.invalid.length} 条；未知字段 {imported.unknown_fields.length} 条；越界 {imported.out_of_range.length} 条。</p>
        {[['未关联', imported.unmatched], ['待确认', imported.pending_confirmation], ['字段或值错误', imported.invalid], ['未知字段', imported.unknown_fields], ['越界', imported.out_of_range]].map(([name, rows]) => <details key={String(name)}><summary>{String(name)}</summary><pre>{JSON.stringify(rows, null, 2)}</pre></details>)}
        {!!imported.pending_confirmation.length && <button onClick={() => void work(() => importCSV(true))}>确认覆盖并重新导入</button>}</div>}
    </fieldset></>}
    </div><div className="md-col-right">
    <fieldset disabled={busy || classBusy || prep.running}><legend>选择训练样品</legend>
      <button onClick={() => setSelected(Object.fromEntries(members.map(row => [row.cube_id, true])))}>全选</button>
      <button onClick={() => setSelected(Object.fromEntries(members.map(row => [row.cube_id, !!row.run_id])))}>只选已就绪样品</button>
      <button onClick={() => void work(refresh)}>刷新当前结果</button>
      <button onClick={() => setSelected(Object.fromEntries(members.map(row => [row.cube_id, !!row.annotation_id])))}>只选已标注</button>
      <button onClick={() => setSelected(Object.fromEntries(members.map(row => [row.cube_id, false])))}>清空选择</button>
      <div className="md-samples">{members.filter(member => byId.has(member.cube_id)).map(member => <label key={member.cube_id}><input type="checkbox" checked={!!selected[member.cube_id]} onChange={e => setSelected(old => ({...old,[member.cube_id]:e.target.checked}))} />
        {displayName(byId.get(member.cube_id)!)}<small>{member.run_id ? '就绪' : member.annotation_id ? '待预处理' : '待标注'}</small></label>)}</div>
      <label>本地预处理<select value={recipeId} onChange={e => setRecipeId(e.target.value)}>
        <option value="">选择配方</option>
        {recipes.map(item => <option key={item.id} value={item.id}>{item.name}</option>)}
      </select></label>
      {recipe && <p>{recipe.pipeline.steps.map(step => step.op).join(' → ')}。如标注有修改，处理时会保存当前工作态。完成后将使用新结果。</p>}
      <button disabled={!recipe || !selectedMembers.length || selectedMembers.some(row => !row.annotation_id)}
        onClick={() => void work(prepare)}>预处理所选样品（{selectedMembers.length}）</button>
      {prep.results.some(row => row.error) && <button onClick={() => {
        const failed = new Set(prep.results.filter(row => row.error).map(row => row.id));
        setSelected(Object.fromEntries(members.map(row => [row.cube_id, failed.has(row.cube_id)])));
      }}>
        只选上次失败项</button>}
    </fieldset>
    {!!prep.total && <p role="status">预处理 {prep.results.length}/{prep.total} · 失败 {prep.results.filter(row => row.error).length} 项，可在任务中心查看详情或停止。</p>}
    {task === 'classification' ? <LocalClassification members={selectedMembers} records={records} onOpenResults={onOpenResults}
      disabled={busy || prep.running} onBusy={setClassBusy} /> : <>
    <fieldset disabled={busy || prep.running}><legend>回归训练配置</legend>
      <p role="status">已选 {selectedMembers.length} 个样品 · 有处理结果和测量值 {usable} 个</p>
      {schema && runIds.length > usable && <p>其中 {runIds.length - usable} 个缺少当前字段测量值，将不参与训练。</p>}
      <label>测试集比例<input type="number" step="any" min="0.01" max="0.99" value={ratio} onChange={e => setRatio(Number(e.target.value))} /></label>
      <label>训练集内验证<select value={strategy} onChange={e => setStrategy(e.target.value as 'kfold' | 'loo')}><option value="kfold">KFold</option><option value="loo">留一法 LOO</option></select></label>
      {strategy === 'kfold' && <label>折数<input type="number" min={2} value={folds} onChange={e => setFolds(Number(e.target.value))} /></label>}
      {Math.round(usable * (1 - ratio)) < 15 && <p>训练样品少于 15 个时，建议选择 LOO。</p>}
      <label>手动 LV（留空自动推荐）<input type="number" min={1} value={lv} onChange={e => setLV(e.target.value)} /></label>
      {problem && <p role="status">{problem}</p>}
      <button className="modeling-primary" disabled={!!problem} onClick={() => void work(async () => {
        const row = await modeling.train({ task: 'regression', preprocess_run_ids: runIds, target_schema_id: schema, split_strategy: 'ks', test_ratio: ratio, cv_strategy: strategy, cv_folds: strategy === 'loo' ? 2 : folds, seed: 17, ...(lv ? { n_components: Number(lv) } : {}) });
        if (row.status !== 'succeeded') throw new Error(JSON.stringify(row.error ?? '训练尚未成功，请重试。'));
        onOpenResults(row.run_id);
      })}>{busy ? '正在计算…' : '训练 PLS'}</button>
    </fieldset>
    <section className="md-secondary-card"><h3>模型管理</h3>
      <div className="md-secondary-actions">
        <button disabled={busy} onClick={() => setView('registry')}>模型注册</button>
        <button disabled={busy} onClick={() => setView('inference')}>批量推理</button>
      </div>
      <p>训练完成后可在此注册候选模型，或对已注册模型执行批量推理。</p>
    </section></>}
    </div>
    </div>
  </section>;
}
