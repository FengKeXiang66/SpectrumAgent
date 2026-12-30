import assert from 'node:assert/strict';
import test from 'node:test';
import { readFile } from 'node:fs/promises';
import { Children, createElement } from 'react';
import { renderToStaticMarkup } from 'react-dom/server';
import { createServer } from 'vite';
import { guideCards, guideFill, guideUndo, operatorGroups, workflowGuide } from '../src/components/assistant/workflow-guide.ts';

const initial = {projectId: 'project', records: [], catalogPhase: 'ready', state: {entries: [], pending: null}};
const step = (tool, result_summary = {}, status = 'ok') => ({event: 'step', data: {tool: 'experiments.' + tool, status, result_summary}});
const inference = (ready, editable = true) => step('inference_presentation', {
  inference_card_json: JSON.stringify({revision: 1, todo: '核对推理输入', groups: [], changes: [], envi: true, ready, editable}),
});
const study = step('study_preview', {study_confirm: '确认探索性寻优'});
const draft = step('draft_presentation', {draft_ready: false, draft_todo: '对齐波长并补测试集\n更多细节',
  draft_revision: 3, wavelength_label: '共同波段', study_folds: 2});
const ready = step('draft_presentation', {draft_ready: true,draft_revision:5,draft_review_token:'train'});
const reviewed = (kind, extra={}) => {
  const revision = kind==='inference' ? 1 : 5;
  const review_token = {experiment:'train',study:'study',inference:'infer'}[kind];
  const draft = {active:true,revision,review_token,run_status:'idle',ready:true};
  return {workflow_state:{
    stage:{experiment:'training_draft_ready',study:'study_preview',inference:'inference_draft_ready'}[kind],
    active_confirmation:{kind,revision,review_token},
    training_draft:kind==='experiment'?draft:{revision:5,active:true,run_status:'idle'},
    ...(kind==='inference'?{inference:{...draft,envi:true}}:{}),
    ...(kind==='study'?{study:{preview_pending:true,study_id:review_token,exploratory:true}}:{}),
    ...extra}};
};
const archive = step('history_select', {archived_experiment_id: 'experiment-123', model_id: 'model-123', status: 'succeeded'});
const intake = {event: 'done', data: {data_intake: {stage: 'review'}}};
const record = workflow_status => ({workflow_status});
const get = (entries = [], options = {}, tasks) => workflowGuide({
  ...initial, ...options, state: {entries, pending: options.pending},
}, tasks);

test('guide follows the eleven stages and the current conversation cards', () => {
  assert.equal(get([inference(true)], {projectId: null, pending: {}}).stage, 'no_project');
  assert.equal(get([inference(true)], {pending: {}}).stage, 'pending_approval');
  const predicting = get([archive, draft, study, inference(true)], {active:reviewed('inference')});
  assert.equal(predicting.stage, 'inference_draft');
  assert.equal(predicting.actions[0].destination, 'inference');
  assert.ok(!predicting.actions.some(item => ['确认推理','取消推理','探查前景'].includes(item.prompt)));
  assert.ok(predicting.actions.some(item => item.prompt === '回到训练方案编辑'));
  assert.equal(get([inference(false)]).actions[0].label, '补充推理数据目录');
  assert.equal(get([archive, draft, study, inference(true, false)]).stage, 'study_preview');
  const tuning = get([archive, draft, study], {active:reviewed('study')});
  assert.equal(tuning.stage, 'study_preview');
  assert.deepEqual(tuning.actions[0], {destination:'study',label:'查看寻优方案', prompt:'查看寻优方案'});
  assert.ok(tuning.actions.some(item => item.prompt === '回到训练方案编辑'));
  const incomplete = get([archive, draft]);
  assert.equal(incomplete.stage, 'training_draft_incomplete');
  assert.equal(incomplete.note, '对齐波长并补测试集');
  assert.ok(incomplete.actions.some(item => item.destination === 'training' && item.label==='查看波长建议'));
  assert.ok(incomplete.actions.some(item => item.label === '指定测试集'));
  assert.ok(incomplete.actions.some(item => item.prompt.includes('2 折')));
  const training = get([archive, ready]);
  assert.equal(training.stage, 'training_draft_ready');
  assert.deepEqual(training.steps.map(item => item.status), ['done','done','current','upcoming','upcoming']);
  assert.ok(training.actions.some(item => item.prompt.includes('3 折')));
  const saved = get([intake, archive]);
  assert.equal(saved.stage, 'archived_result');
  assert.ok(saved.actions.some(item => item.prompt === '回到训练方案编辑'));
  assert.deepEqual(saved.actions[0], {label:'解读关键波段与模型权重', prompt:'解读刚才实验的关键波段重要性和模型权重'});
  assert.ok(saved.actions.some(item => item.prompt.includes('model-123')));
  assert.equal(get([intake], {records: [record('ready')]}).stage, 'intake_active');
  assert.equal(get([], {records: [record('need_annotation')]}).stage, 'awaiting_annotation');
  const imported = {event:'done', data:{data_intake:{stage:'imported', imported_count:2, ready_count:0}}};
  assert.match(get([imported], {records:[{}]}).note, /本次导入的数据尚未保存标注/);
  const project = get([], {records: [record('need_preprocess'),record('need_annotation')]});
  assert.equal(project.stage, 'ready_for_training');
  const preview = {destination:'auto',label: '预览自动标注', prompt: '开始自动标注'};
  assert.deepEqual(project.actions.find(item => item.prompt === preview.prompt), preview);
  const allSaved = get([], {records: [record('need_preprocess'), record('ready')]});
  assert.equal(allSaved.actions.some(item => item.prompt === preview.prompt), false);
  assert.equal(get([{event: 'done', data: {data_intake: {stage:'imported', ready_count:1}}}], {catalogPhase:'loading'}).stage, 'ready_for_training');
  assert.equal(get().stage, 'empty_project');
});

test('catalog loading or missing workflow status does not assert annotation counts', () => {
  for (const options of [{catalogPhase:'loading', records: [record('need_annotation')]}, {records: [{}]}]) {
    const result = get([], options);
    assert.match(result.note, /待核对/);
    assert.doesNotMatch(result.note, /0 个|尚未保存标注/);
  }
});

test('historical or invalidated cards cannot reactivate, and verified task results use archive identifiers', () => {
  for (const tool of ['run','draft_cancelled'])
    assert.equal(guideCards([ready, step(tool)]).latestDraft, -1);
  for (const invalidator of [step('run'), step('study'), step('study_preview_cancelled'),
    step('draft_presentation', {study_preview_invalidated:true})])
    assert.equal(guideCards([study, invalidator]).latestStudyPreview, -1);
  assert.equal(guideCards([ready,step('run',{},'error')]).latestDraft, 0);
  const run = step('run', {experiment_task_id:'task', status:'queued'});
  assert.equal(get([ready, run]).steps[3].status, 'current');
  const result = get([run], {}, {task:{status:'succeeded', experimentId:'archive-from-poll'}});
  assert.equal(result.stage, 'archived_result');
  assert.ok(result.actions.some(item => item.prompt.includes('archive-from-poll')));
  const report = get([study,step('study',{study_id:'study'})], {}, {study:{status:'succeeded'}});
  assert.equal(report.stage, 'archived_result');
  assert.ok(report.actions.every(item => !item.prompt.includes('使用模型')));
});

test('each downstream stage links back to editing preprocessing and training', () => {
  const completed = step('study', {study_id:'study', status:'succeeded'});
  for (const entries of [[study], [completed], [archive], [inference(true)]]) {
    assert.ok(get(entries).actions.some(item => item.label === '返回修改预处理与训练方案' && item.prompt === '回到训练方案编辑'));
  }
  assert.ok(get([archive]).actions.some(item => item.label === '基于归档实验数据寻优'));
});

test('the unified guide proposes CSV splitting and marks selection complete', () => {
  const grouped = get([step('draft_presentation',{csv_selection:true,csv_grouped:true,input_kind:'npz',needs_test:true})]);
  assert.equal(grouped.steps[1].label,'标注／选表');
  assert.equal(grouped.steps[1].status,'done');
  assert.deepEqual(grouped.actions.map(item=>item.label),['按 20% 划分测试集','按分组编号划分测试集','发起 Study 寻优']);
  const rows = get([step('draft_presentation',{csv_selection:true,input_kind:'npz',needs_test:true})]);
  assert.deepEqual(rows.actions.map(item=>item.label),['按 20% 划分测试集','发起 Study 寻优']);
  assert.equal(get([step('draft_presentation',{input_kind:'npz',draft_ready:true})]).steps[1].label,'标注／选表');
  assert.equal(get([ready]).steps[1].label,'标注');
  assert.equal(get([step('inference_run',{inference_run_id:'run',status:'queued'})]).steps[4].status,'current');
});

test('history preview uses the archived ID without changing chat focus', async () => {
  const history=await readFile(new URL('../src/components/assistant/ExperimentHistory.tsx',import.meta.url),'utf8');
  assert.doesNotMatch(history,/agent[.]selectExperiment/);
  assert.match(history,/setSelected[(]row[)].*查看/);
  assert.ok(history.includes('experimentId={selected.experiment_id}'));
});

test('the panel fills only the composer and preserves the original input across fills for undo', async () => {
  const server = await createServer({server: {middlewareMode: true, watch: null, hmr:false}, appType:'custom'});
  try {
    const {default: S01} = await server.ssrLoadModule('/src/screens/S01.tsx');
    const {default: useSession} = await server.ssrLoadModule('/src/components/assistant/useSession.ts');
    const {default: Panel} = await server.ssrLoadModule('/src/components/assistant/WorkflowGuidePanel.tsx');
    let session;
    function Probe() {session = useSession({enabled:true, generation:1}); return null;}
    renderToStaticMarkup(createElement(Probe));
    const html = renderToStaticMarkup(createElement(S01, {session:{...session, ...initial, state:session.state,
      projects:[{id:'project',name:'塑料'}]}}));
    assert.match(html, /aria-pressed="true"[^>]*>对话/);
    assert.match(html, /data-drawer="closed"/);
    assert.match(html, /class="assistant-sidebar-frame" hidden/);
    const {ShellPanels} = await server.ssrLoadModule('/src/shell/AppShell.tsx');
    const expanded = renderToStaticMarkup(createElement(ShellPanels.Provider, {
      value:{left:true,guide:true,showLeft:assert.fail,showGuide:assert.fail}
    },createElement(S01, {session:{...session,...initial,state:session.state,projects:[{id:'project',name:'塑料'}]}})));
    assert.match(expanded, /data-drawer="compact"/);
    assert.match(expanded, /class="assistant-sidebar-resizer"/);
    const sidebar = html.slice(html.indexOf('<aside class="assistant-s01-right"'));
    assert.doesNotMatch(sidebar, /工作流模式|CSV \/ 回归流程/);
    assert.match(sidebar,/算子与工具.*对话上下文.*搜索对话对象.*当前对象与运行信息/s);
    assert.doesNotMatch(sidebar,/下一步建议|操作指引|填入示例/);
    assert.doesNotMatch(sidebar, /class="spectral-tables"|当前 CSV 流程配置与结果|工作区视图/);
    assert.doesNotMatch(html.slice(0, html.indexOf('<aside class="assistant-s01-right"')), /class="spectral-tables"/);
    assert.doesNotMatch(sidebar, /主输入框用途|aria-label="当前工作阶段"/);
    assert.doesNotMatch(html.slice(0, html.indexOf('<aside class="assistant-s01-right"')), /算子提示词模板/);
    const render = (entries, pending, canSend) => {
      const value = {...session, ...initial, active:entries.at(-1)===ready?reviewed('experiment'):null, content:'', canSend, state:{...session.state,entries,pending}};
      return renderToStaticMarkup(createElement(Panel, {session:value, onFill() {}}));
    };
    assert.doesNotMatch(sidebar,/本对话进行中的方案/);
    const overview=renderToStaticMarkup(createElement(Panel,{session:{...session,...initial,active:{workflow_state:{
      stage:'study_preview',training_draft:{active:true,revision:2,run_status:'idle',ready:false},
      inference:{active:true,revision:4,ready:true},study:{preview_pending:true},sampling:'review',
      csv_import:{pending:true,ready:false}}}},onSampling:assert.fail,onFill:assert.fail}));
    assert.doesNotMatch(render([ready],null,true),/>关闭训练方案</);
    assert.match(overview,/>继续编辑训练方案<.*>关闭训练方案<.*>关闭寻优方案<.*>关闭推理方案</s);
    assert.match(overview,/本对话进行中的方案.*训练 · 修订 2 · 待补充.*寻优 · 待确认.*推理 · 修订 4 · 待确认.*打开采样卡.*CSV 导入 · 待补充/s);
    const samplingPanel = (entries, status, stage, samplingHidden=false) => renderToStaticMarkup(createElement(Panel, {
      session:{...initial, content:'', canSend:true, records:[record(status)], state:{entries,pending:null},
        active:stage ? {workflow_state:{stage}} : null},
      samplingHidden, onSampling:assert.fail, onFill:assert.fail,
    }));
    for (const [entry,stage] of [[ready,'training_draft_ready'],[archive,'archived_result']]) {
      const panel=samplingPanel([entry],'need_preprocess');
      assert.ok(panel.includes('data-stage="'+stage+'"'));
      assert.equal(panel.split('从已保存标注提取光谱').length,2);
    }
    assert.match(samplingPanel([],'ready'),/用当前已保存标注建立分类训练方案.*从已保存标注提取光谱/);
    assert.doesNotMatch(samplingPanel([],'ready','sampling_review',false),/从已保存标注提取光谱/);
    assert.match(samplingPanel([],'ready','sampling_review',true),/<button type="button">从已保存标注提取光谱/);
    for (const hidden of [false,true])
      assert.doesNotMatch(samplingPanel([],'ready','sampling_running',hidden),/从已保存标注提取光谱/);
    assert.doesNotMatch(samplingPanel([ready],'need_annotation'),/从已保存标注提取光谱/);
    for(const panel of [render([],null,true),render([archive],null,false),render([ready],{},true)]){
      assert.doesNotMatch(panel,/波段聚合|下一步建议|填入示例/);
    }
    const cnn=operatorGroups.find(g=>g.title==='分类模型').actions.find(a=>a.label==='1D-CNN（深度学习）');
    assert.equal(cnn.prompt,'模型改用 1D-CNN');
    assert.equal(operatorGroups.find(g=>g.title==='波段与取谱').actions.find(a=>a.label==='波段聚合').prompt,'添加波段聚合，按宽度 20 nm 取均值');
    assert.match(render([ready], null, false), /<button[^>]*disabled=""[^>]*><span>查看训练方案/);
    assert.match(render([ready], {}, true), /请先在对话区批准或拒绝确认卡/);

    let input = '保留这段原稿', last = null;
    const fill = prompt => {last = guideFill(input, prompt, last); input = prompt;};
    for (const item of get([ready]).actions)fill(item.prompt);
    assert.match(input, /3 折/);
    assert.equal(guideUndo(input, last), '保留这段原稿');
    assert.equal(guideUndo('我又手改了', last), undefined);
    input = guideUndo(input, last);
    assert.equal(input, '保留这段原稿');
  } finally {await server.close();}
});

test('Study owns confirmation, running progress and candidate selection until the next draft', () => {
  const run=step('study',{study_id:'s'});
  const entries=[archive,ready,study,run];
  assert.equal(guideCards([ready,study]).latestDraft,-1);
  for (const status of ['queued','running']) {
    const result=get(entries,{}, {s:{status}});
    assert.equal(result.steps[3].status,'current');
    assert.deepEqual(result.actions,[]);
    assert.equal(guideCards(entries,{s:{status}}).latestDraft,-1);
  }
  const done={s:{status:'succeeded'}};
  assert.ok(get(entries,{},done).actions.some(a=>a.label.includes('采用最高分')));
  assert.equal(get([...entries,ready],{},done).stage,'training_draft_ready');
  assert.equal(guideCards([study,ready]).latestStudyPreview,-1);
  const query=step('study',{study_id:'s', study_query:true});
  assert.equal(get([...entries,ready,query],{},done).stage,'training_draft_ready');
  assert.equal(get([...entries,study,query],{},done).stage,'study_preview');
});

test('reopened trained revision offers the original result without asking for missing inputs', () => {
  const training_draft={active:true,run_status:'idle',experiment_id:'abc',awaiting_edit:true};
  const reopened=get([],{active:{workflow_state:{stage:'training_draft_incomplete',training_draft}}});
  assert.equal(reopened.actions[0].label,'查看原实验结果');
  assert.doesNotMatch(JSON.stringify(reopened),/待补充|补齐训练方案/);
  const afterStudyCancel=get([],{active:{workflow_state:{stage:'training_draft_incomplete',
    training_draft:{active:true,run_status:'idle',experiment_id:null,awaiting_edit:true}}}});
  assert.equal(afterStudyCancel.actions[0].label,'查看训练方案');
  assert.doesNotMatch(JSON.stringify(afterStudyCancel),/待补充|补齐训练方案|查看实验 null/);
});

test('session snapshot wins over stale receipts even outside the last 50 messages', () => {
  const entries = [ready, ...Array.from({length:55},()=>({event:'done', data:{content:'你好'}}))];
  function from(stage, extra={}) {
    return workflowGuide({...initial, state:{entries,pending:null}, active:{workflow_state:{stage,...extra}}});
  }
  assert.equal(from('empty').stage, 'empty_project');
  assert.equal(from('data_intake',{data_intake:{stage:'imported', ready_count:0}}).stage,'awaiting_annotation');
  assert.equal(from('csv_review',{csv_import:{ready:true}}).stage,'intake_active');
  assert.equal(from('csv_imported').projectCsv,true);
  assert.equal(from('training_draft_incomplete',{training_draft:{input_kind:'csv',needs_test:true}}).actions[0].label,'按 20% 划分测试集');
  assert.equal(from('training_draft_ready',reviewed('experiment').workflow_state).actions[0].prompt,'查看训练方案');
  assert.equal(from('study_preview',reviewed('study').workflow_state).actions[0].prompt,'查看寻优方案');
  assert.ok(!from('training_draft_ready',{training_draft:{revision:5,ready:true}}).actions.some(a=>a.prompt==='确认训练'));
  assert.ok(!from('inference_draft_ready').actions.some(a=>a.prompt==='确认推理'));
  for(const stage of ['study_running','training_running','inference_running'])assert.equal(from(stage).actions.length,0);
  assert.equal(from('study_completed').actions[0].label,'查询寻优结果');
  assert.equal(from('experiment_archived',{latest_experiment_id:'real-experiment'}).actions[0].label,'解读关键波段与模型权重');
  assert.equal(from('inference_draft_ready',reviewed('inference').workflow_state).actions[0].prompt,'查看推理方案');
  assert.equal(from('inference_draft_incomplete').actions[0].label,'补充推理数据目录');
  assert.equal(from('inference_completed').actions[0].label,'查看推理结果');
});

test('independent training and inference cards survive unrelated actions',()=>{
  const both=[ready,inference(true)];
  const cards=guideCards(both);
  assert.deepEqual([cards.latestTrainingDraft,cards.latestInferenceDraft,cards.latestDraft],[0,1,1]);
  for(const tool of ['inference_run','inference_draft_cancelled']){
    const left=guideCards([...both,step(tool)]);
    assert.deepEqual([left.latestTrainingDraft,left.latestInferenceDraft,left.latestDraft],[0,-1,0]);
  }
  for(const tool of ['run','draft_cancelled','study_preview']){
    const left=guideCards([...both,step(tool)]);
    assert.deepEqual([left.latestTrainingDraft,left.latestInferenceDraft],[-1,1]);
  }
});


test('context actions never duplicate image-only controls for a table',()=>{
  for(const [fields,table] of [[{input_kind:'roi_images'},false],[{csv_selection:true},true],[{input_kind:'npz'},true]]){
    const view=get([step('draft_presentation',{draft_ready:true,...fields})]);
    assert.equal(view.table,table);
    assert.equal(view.projectCsv,!!fields.csv_selection);
  }
});
