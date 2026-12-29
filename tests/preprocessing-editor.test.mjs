import assert from 'node:assert/strict';
import test from 'node:test';
import { createElement } from 'react';
import { renderToStaticMarkup } from 'react-dom/server';
import { createServer } from 'vite';
import { preprocessingPrompt } from '../src/components/assistant/preprocessing-navigation.ts';
import { validateClassification, formCommand, formInputLabel, recipeMemberStatus } from '../src/components/assistant/preprocessing-form.ts';
import { curveRuns, compilePipeline } from '../src/components/preprocess/pipeline.ts';
import { NAV, SCREEN_TITLE } from '../src/shell/screens.ts';

test('old preprocessing navigation preserves input, targets one sample and has no retired screen', () => {
  assert.equal(NAV.flatMap(group => group.items).some(row => row.screen === 's06'), false);
  assert.equal('s06' in SCREEN_TITLE, false);
  assert.match(preprocessingPrompt('sample-id', ''), /sample-id/);
  assert.match(preprocessingPrompt('sample-id', ''), /分类训练.*回归/);
  assert.match(preprocessingPrompt('sample-id', ''), /统一训练方案/);
  assert.doesNotMatch(preprocessingPrompt('sample-id', ''), /配方/);
  assert.equal(preprocessingPrompt('other-sample', '保留原输入'), '保留原输入');
});

test('classification and recipe parameter contracts remain distinct', () => {
  validateClassification([{ op: 'savgol', window: 5, polyorder: 2, derivative: 1, delta_nm: 5 }]);
  validateClassification([{ op: 'snv' }, { op: 'pca', n_components: 2 }]);
  for (const steps of [
    [{ op: 'sg_derivative', order: 1 }],
    [{ op: 'savgol', window: 4, polyorder: 2, derivative: 1, delta_nm: 5 }],
    [{ op: 'savgol', window: 5, polyorder: 2, derivative: 1 }],
    [{ op: 'pca' }], [{ op: 'snv', ddof: 3 }], [{ op: 'l2', epsilon: 0 }],
  ]) assert.throws(() => validateClassification(steps));
  assert.throws(() => compilePipeline([{ op: 'savgol', version: 1, params: {} }], [1, 2, 3], 3));
  assert.deepEqual(curveRuns([1, null, 2, 3, NaN]), [[[0, 1]], [[2, 2], [3, 3]]]);
  const command = formCommand({ kind: 'classification', action: 'update', expected_revision: 3 });
  assert.equal(formInputLabel(command), '分类预处理：提交参数修改');
  assert.equal(formInputLabel('你好'), '你好');
  assert.equal(recipeMemberStatus({ recipe_id: 'new', members: [{ cube_id: 'cube', recipe_id: 'old', status: 'ready' }] }, 'cube'), 'need_preprocess');
  assert.equal(recipeMemberStatus({ recipe_id: 'same', members: [{ cube_id: 'cube', recipe_id: 'same', status: 'ready' }] }, 'cube'), 'ready');
});

test('conversation retains parameter forms without parallel workflow entries and serializes only a fixed read operation', async () => {
  const server = await createServer({ server: { middlewareMode: true, watch: null, hmr: false }, appType: 'custom' });
  try {
    const { default: Fields, simplePreset } = await server.ssrLoadModule('/src/components/assistant/ClassificationPreprocessingFields.tsx');
    const { default: PipelineEditor } = await server.ssrLoadModule('/src/components/preprocess/PipelineEditor.tsx');
    const { agentClient } = await server.ssrLoadModule('/src/components/assistant/api.ts');
    const { default: AssistantBar } = await server.ssrLoadModule('/src/components/assistant/AssistantBar.tsx');
    const { default: Editor } = await server.ssrLoadModule('/src/components/assistant/PreprocessingEditorCard.tsx');
    const { default: useSession } = await server.ssrLoadModule('/src/components/assistant/useSession.ts');
    const calls = [];
    const client = agentClient(async (command, body) => { calls.push([command, body]); return { kind: 'recipe' }; });
    await client.preprocessingEditor('session', 'recipe', 'cube');
    assert.deepEqual(calls, [['agent_forward', { request: { op: 'preprocessing_editor', id: 'session', kind: 'recipe', cube_id: 'cube' } }]]);
    assert.equal(simplePreset([]),'raw');
    assert.equal(simplePreset([{op:'snv',ddof:1}]),'snv');
    assert.equal(simplePreset([{op:'l2'}]),'l2');
    for(const steps of [[{op:'l2',epsilon:0.02}],[{op:'snv',ddof:0}],[{op:'snv'},{op:'center'}]]){
      assert.equal(simplePreset(steps),undefined);
      assert.doesNotMatch(renderToStaticMarkup(createElement(Fields,{steps,onChange:assert.fail})),/保留原谱/);
    }
    const quick=renderToStaticMarkup(createElement(Fields,{steps:[],operators:['snv'],onChange:assert.fail}));
    assert.match(quick,/保留原谱.*SNV 标准化.*自定义步骤与参数/s);
    assert.doesNotMatch(quick,/L2 归一化/);
    const fields = renderToStaticMarkup(createElement(Fields, { disabled: false, steps: [
      { op: 'savgol', window: 9, polyorder: 3, derivative: 1, delta_nm: 5 }, { op: 'pca', n_components: 2 },
    ], onChange() {} }));
    assert.match(fields, /波长步长 nm/); assert.match(fields, /value="9"/); assert.match(fields, /训练折内拟合/);
    const recipe = renderToStaticMarkup(createElement(PipelineEditor, { steps: [{ op: 'sg_derivative', version: 1,
      params: { window: 5, polyorder: 2, order: 1 } }], initialAxis: [1, 2, 3, 4, 5], bands: 5, onChange() {} }));
    assert.match(recipe, /sg_derivative/); assert.match(recipe, /order/);
    function Probe({ recipeEditor }) {
      const session = useSession({ enabled: true, generation: 1 });
      const value = {...session, projectId:'test-project', canSend:true};
      if (recipeEditor) return createElement(Editor, {session:value, kind:'recipe', onClose() {}});
      return createElement(AssistantBar, {session:value, onHistory() {}, onViewer() {}});
    }
    const editor = renderToStaticMarkup(createElement(Probe, {recipeEditor:true}));
    assert.match(editor, /工作台高级配方/);
    assert.doesNotMatch(editor, /回归／高级配方/);
    const html = renderToStaticMarkup(createElement(Probe));
    assert.doesNotMatch(html, /分类预处理参数|回归／高级配方参数|主输入框用途/);
    assert.doesNotMatch(html, /当前阶段：/);
    assert.match(html, /选择目录导入数据/);
  } finally { await server.close(); }
});
