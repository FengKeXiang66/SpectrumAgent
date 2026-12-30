import assert from 'node:assert/strict';
import { readFile } from 'node:fs/promises';
import test from 'node:test';
import { actionLabel } from '../src/components/assistant/ui-actions.ts';
import { requests } from '../src/components/assistant/api.ts';

test('assistant transport forwards typed actions without turning them into text', () => {
  const ui_action = {kind:'inference_adjust',expected_revision:2,quality:{saturation:null}};
  assert.deepEqual(requests.sendMessage('session', {request_id:'request',ui_action}), {
    op:'send_message',id:'session',body:{request_id:'request',ui_action},
  });
  assert.equal(actionLabel({kind:'intake_select_mode', intake_id:'internal-id', mode:'unlabeled'}), '按未标注直接导入');
  assert.equal(actionLabel({kind:'study_adopt',study_id:'internal-id',candidate_id:42}), '采用候选 42');
  const confirmation = {kind:'csv_import_confirm',operation_ref:'csv-ui:operation',review_token:'review',next_intent:'training'};
  assert.equal(actionLabel(confirmation), '确认导入 CSV');
  assert.deepEqual(requests.sendMessage('session',{ui_action:confirmation}).body,{ui_action:confirmation});
  const update = {kind:'csv_import_update',source_ref:'S1',expected_sha256:'a'.repeat(64),wavelength_unit:'um',target_kind:'regression'};
  assert.equal(actionLabel(update), '更新 CSV 导入声明');
  assert.deepEqual(requests.sendMessage('session',{ui_action:update}).body,{ui_action:update});
  const fixed = {kind:'apply_explicit_bands',wavelengths_nm:[1100,1120],tolerance_nm:1};
  assert.deepEqual(requests.sendMessage('session',{ui_action:fixed}).body,{ui_action:fixed});
  assert.equal(actionLabel(fixed),'用 2 个固定波段更新训练方案');
  assert.equal(actionLabel({...fixed,source_label:'diff_bands'}),'用前 2 个差异波段更新训练方案');
  assert.equal(actionLabel({...fixed,source_label:'key_bands'}),'用前 2 个关键波段更新训练方案');
  assert.equal(actionLabel({...fixed,source_label:'frozen_bands'}),'用冻结入选波段（2 个）更新训练方案');
  const profile = {kind:'data_profile_run',source_kind:'project_csv',table_id:'43103baa-1c5d-4bcd-8263-27120be03fd0'};
  assert.equal(actionLabel(profile),'查看数据分布');
  assert.deepEqual(requests.sendMessage('session',{ui_action:profile}).body,{ui_action:profile});
  assert.equal(actionLabel({kind:'csv_start_training',table_id:'table'}), '新建训练方案 · table');
  assert.equal(actionLabel({kind:'csv_start_training',table_id:'table',test_table_id:'external',revision:2}), '更换测试表 · external');
  assert.equal(actionLabel({kind:'inference_from_csv',table_id:'table'}), '用已归档模型预测此表');
  for(const [kind,label] of Object.entries({experiment_resume:'回到训练方案编辑',experiment_cancel:'关闭训练方案',study_cancel:'关闭寻优方案',inference_cancel:'关闭推理方案'})){
    assert.equal(actionLabel({kind}),label);
    assert.deepEqual(requests.sendMessage('session',{ui_action:{kind}}).body,{ui_action:{kind}});
  }
  const completion={kind:'annotation_complete',cube_ids:['first','last']};
  assert.equal(actionLabel(completion),'标注完成，配置预处理与训练');
  assert.deepEqual(requests.sendMessage('session',{ui_action:completion}).body,{ui_action:completion});
  assert.deepEqual(requests.sendMessage('session',{content:'好的，确认训练吧'}).body,{content:'好的，确认训练吧'});
});

test('card handlers issue actions and keep separate draft composer affordances', async () => {
  const contracts = {
    BandReuse: ['apply_explicit_bands','onAction(bandAction(waves.slice(0, n)','onAction(bandAction(frozen'],
    CsvImportCard: ['csv_import_update','csv_import_confirm','csv_start_training','inference_from_csv','data_profile_run'],
    DataIntakeCard: ['intake_select_mode','intake_create_labels','data_profile_run'],
    DataProfileCard: ['data_profile_advice','agent.dataProfileExport'],
    SpectralTablesPanel: ['data_profile_run'],
    AssistantBar: ['experiment_cancel','study_cancel','session.sendAction','experiment_confirm','study_confirm','study_switch_target'],
    ExperimentResults: ['experiment_explain','study_from_archive'],
    StudyCard: ['study_adopt'],
    StudyLeaderboard: ['study_adopt'],
    InferenceDraftCard: ['inference_cancel','inference_confirm','inference_probe','inference_restart','inference_view_latest'],
    ForegroundProbeCard: ['inference_probe'],
    InferenceAdjustmentForm: ['inference_adjust'],
    SampleEvaluationCard: ['sampleEvaluationAction'],
  };
  for (const [component, actions] of Object.entries(contracts)) {
    const code = await readFile(new URL('../src/components/assistant/' + component + '.tsx', import.meta.url),'utf8');
    if (component==='BandReuse') assert.doesNotMatch(code,/JSON\.stringify|explicitBandsPrompt|onUseBands/);
    for (const action of actions) assert.ok(code.includes(action), component + ' must send ' + action);
    assert.doesNotMatch(code, /(?:send|onAction)\s*\(\s*['"\`]/);
  }
  const assistant = await readFile(new URL('../src/components/assistant/AssistantBar.tsx', import.meta.url),'utf8');
  assert.doesNotMatch(assistant,/prepareInference|editDraft\('使用模型 '/);
  const history = await readFile(new URL('../src/screens/S01.tsx',import.meta.url),'utf8');
  assert.doesNotMatch(history,/fillComposer\('使用模型 '/);
  assert.match(assistant,/event\.preventDefault\(\); void submit\(\)/);
  assert.ok(assistant.includes('return session.submitComposer(content)'));
  const sessionHook = await readFile(new URL('../src/components/assistant/useSession.ts', import.meta.url),'utf8');
  assert.ok(sessionHook.includes('request({content:composeOutgoingMessage(text,composer.current.draft.files)}, {fromComposer:true})'));
  assert.match(sessionHook,/!options\.fromComposer \|\| typedInput\.current !== body\.content \|\| body\.operator_prompt/);
  assert.ok(sessionHook.includes('if(outgoing&&!accepted)'));
  assert.match(assistant,/experiments\.csv_import_presentation/);
  assert.ok(assistant.includes('const pendingRoles = active && Object.keys(roles).length>0;'));
  assert.ok(assistant.includes('const useDraft = canAct && !pendingRoles;'));
  assert.match(assistant,/active&&!guide&&typeof card\.input_kind==='string'&&<button disabled=\{!useDraft\}\s+onClick=\{\(\)=>send\(\{kind:'data_profile_run',source_kind:'active_draft'\}\)\}>\s*\{card\.csv_selection===true&&card\.needs_test===false\?'分析训练集':card\.has_preprocessing===true\?'对比预处理前后分布':'查看训练集分布'/);
  assert.doesNotMatch(assistant,/CsvWorkflow|pipelineCardActionAllowed|ExtractionPanelView/);
});
