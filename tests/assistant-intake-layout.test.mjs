import assert from 'node:assert/strict';
import test from 'node:test';
import { createElement } from 'react';
import { renderToStaticMarkup } from 'react-dom/server';
import { createServer } from 'vite';

const intake = {
  id: 'batch', stage: 'imported', mode: 'unlabeled', image_names: ['plastic'], annotation_names: [],
  image_count: 11, imported_count: 11, ready_count: 0, issue_count: 0, classes: [],
};
const labels = ['pet','pp','pe'].map(name => ({id: name, name}));
const render = (Component, props) => renderToStaticMarkup(createElement(Component, props));
const beforeMore = html => html.split('<details class="intake-more"')[0];
const buttons = html => Array.from(html.matchAll(/<button[^>]*>([^<]*)<\/button>/g), match => match[1]);

test('chat keeps the current intake decision visible and secondary tools accessible', async t => {
  const server = await createServer({server:{middlewareMode:true,watch:null,hmr:false},appType:'custom'});
  t.after(() => server.close());
  const component = async name => (await server.ssrLoadModule('/src/components/assistant/'+name+'.tsx')).default;
  const Intake = await component('DataIntakeCard');
  const Guide = await component('WorkflowGuidePanel');
  const Bar = await component('AssistantBar');
  const Review = await component('AnnotationReviewCard');
  const card = (changes, props) => render(Intake, {
    card:{...intake,...changes}, active:true,enabled:true,message(){},send(){},edit(){},...props,
  });
  const session = {
    goals:{state:null},canSend:true,enabled:true,content:'',projectId:'p',projects:[{id:'p',name:'测试'}],
    records:[],choices:[],historyBefore:null,activeSessionId:'chat',
    active:{id:'chat',project_id:'p',current_intake:{...intake,labels},
      annotation_brief:{stage:'imported',imported:11,remaining:11,saved:0,label_count:3}},
    state:{entries:[]},
  };
  await t.test('completed results open confirmed images; mixed batches keep separate actions', async () => {
    const Task = await component('AutomaticTaskCard');
    const initial = {operation:'start',status:'completed',scheme:'自动筛选单波段阈值',ready:14,
      done:14,attempt:14,review_saved:14,errors:{},images:[],
      saved_images:Array.from({length:14},(_,n)=>({id:String(n),ref:'job'+n,name:'图'+n}))};
    const html = render(Task,{id:'s',initial,session});
    assert.match(html,/查看已保存标注 · 14 张/);
    const saved = {...initial,total:14};
    assert.match(render(Task,{id:'s',initial:saved,session}),/已全部保存 14 张 · 展开/);
    for(const state of [{failed:1},{empty:1},{pending:1},{images:[{id:'1'}]}]){
      assert.match(render(Task,{id:'s',initial:{...saved,...state},session}),/收起/);
    }
    assert.doesNotMatch(render(Task,{id:'s',initial:{...saved,status:'running'},session}),/收起|已全部保存/);
    assert.doesNotMatch(html,/查看结果|核对并保存|核对标注状态/);
    const mixed = render(Task,{id:'s',initial:{...initial,images:[{id:'15',ref:'new',name:'其他'}]},session});
    assert.match(mixed,/核对并保存 · 1 张/);
    assert.match(mixed,/查看已保存标注 · 14 张/);
  });
  await t.test('outdated desktop and rejected input never send or lock the session', async () => {
    const {agentClient}=await server.ssrLoadModule('/src/components/assistant/api.ts');
    const runtime={assistant_transport:{protocol:1,cancel:true,progress:true,annotation_actions:2},
      desktop_transport:{protocol:1,stream:true}};
    const calls=[];
    const rejected={error:'INVALID_REQUEST',context:{pre_execution:true}};
    const client=agentClient(async (op,{request})=>{
      if(op==='agent_forward' && request.op==='get_runtime')return runtime;
      calls.push(op);
      throw rejected;
    });
    const send=kind=>client.sendMessage('s',{ui_action:{kind,intake_id:'batch'},request_id:'r'},()=>{});
    for(const kind of ['intake_preview_folders','intake_preview_auto'])
      await assert.rejects(send(kind),{error:'ASSISTANT_RUNTIME_MISMATCH',pre_execution:true});
    assert.equal(calls.length,0);
    const oldWindow=globalThis.window;
    try {
      globalThis.window={__TAURI_INTERNALS__:{transformCallback:()=>42}};
      runtime.desktop_transport.annotation_actions=2;
      await assert.rejects(send('intake_preview_folders'),{error:'ASSISTANT_ACTION_REJECTED',pre_execution:true});
      rejected.context={};
      await assert.rejects(send('intake_preview_folders'),err=>err===rejected);
      assert.deepEqual(calls,['agent_stream','agent_stream']);
    } finally {
      if(oldWindow===undefined)delete globalThis.window;
      else globalThis.window=oldWindow;
    }
  });
  await t.test('observed replies do not mint cards or business success badges', async () => {
    const {entryBusiness} = await server.ssrLoadModule('/src/components/assistant/presentation.ts');
    for (const reply_status of ['replied',undefined]) {
      const entries = [{event:'done',data:{content:'已保存并出卡。',step_count:0,task_result:'observed',reply_status}}];
      assert.deepEqual(entryBusiness(entries,0),{batch:null,label:'已回复'});
      const html = render(Bar,{session:{...session,state:{entries}}});
      assert.ok(html.includes('已保存并出卡。'));
      const read = [{event:'done',data:{...entries[0].data,step_count:1}}];
      assert.deepEqual(entryBusiness(read,0),{batch:null,label:'仅查询 · 未执行修改'});
      assert.doesNotMatch(html,/确认训练|任务已完成|已执行成功|查看结果/);
    }
  });
  await t.test('persisted progress precedes the model reply in live and restored chat', async () => {
    const {parseSse,reduceChat,initialChat} = await server.ssrLoadModule('/src/components/assistant/sse.ts');
    const note = '第2步已完成 · 第3步未执行 · 本轮未改方案';
    const event = {content:'继续第3步。',step_count:1,task_result:'succeeded',
      step_plan:{step:2,total:4,waiting:true,revision:3,advanced:false,note}};
    const events = parseSse('event: done\ndata: '+JSON.stringify(event)+'\n\n');
    const live = reduceChat(initialChat,{type:'events',events});
    const restored = reduceChat(initialChat,{type:'hydrate',entries:JSON.parse(JSON.stringify(live.entries)),pending:null});
    for (const state of [live,restored]) {
      const html = render(Bar,{session:{...session,state}});
      assert.ok(html.includes(note) && html.indexOf(note)<html.indexOf(event.content));
    }
    const failed = {event:'error',data:{code:'PLAN_STEP_BOUNDARY',detail:'版本不符',
      step_plan:{step:3,total:4,waiting:false,revision:4,advanced:true,note:'本轮进入第3步 · 未完成'}}};
    const html = render(Bar,{session:{...session,state:{entries:[...live.entries,failed]}}});
    assert.match(html,/本轮进入第3步 · 未完成/);
  });
  await t.test('a missing draft receipt can refill only the original user request', async () => {
    const {unsavedWorkspacePrompt} = await server.ssrLoadModule('/src/components/assistant/workflow-guide.ts');
    const original = '使用当前项目中全部18张图片，建立分类训练方案。只建稿不启动训练。';
    const missing = {event:'done',data:{reply_status:'needs_input',content:'本轮没有对应的操作回执，无法确认变更或执行结果。请核对当前状态。'}};
    const entries = [
      {event:'user',data:{content:original}},
      {event:'step',data:{tool:'workspace.current',status:'ok',result_summary:{annotated_count:18}}},
      {event:'done',data:{content:'配置草稿，模型建议。需要我继续吗？'}},
      {event:'user',data:{content:'继续'}}, missing,
    ];
    const workflow = {stage:'empty', training_draft:null, active_confirmation:null};
    const chat = (patch={})=>render(Bar,{session:{...session,state:{entries},
      active:{id:'chat',project_id:'p',workflow_state:workflow}, ...patch}});
    assert.equal(unsavedWorkspacePrompt(entries, workflow), original);
    assert.match(chat(), /重新填入建稿要求/);
    assert.doesNotMatch(chat({content:'未发送的消息'}), /重新填入建稿要求/);
    assert.equal(unsavedWorkspacePrompt(entries, {...workflow,training_draft:{revision:1}}), undefined);
    assert.equal(unsavedWorkspacePrompt([...entries.slice(0,2), {event:'step',data:{tool:'experiments.workspace_training_prepare',status:'ok'}},missing],workflow),undefined);
    assert.equal(unsavedWorkspacePrompt([...entries.slice(0,2),{event:'done',data:{content:'尚未建立训练草稿，也未启动训练。'}}],workflow),original);
  });
  await t.test('automatic annotation shows only the live decision and keeps results in chat', () => {
    const card={kind:'automatic',operation:'start',review_ref:'b'.repeat(32),total:11};
    const chat = (review,task) => render(Bar,{session:{...session,
      active:{...session.active,annotation_card:review,automatic_task:task}}});
    const scope=chat({...card,guide:'scope'});
    assert.deepEqual(buttons(scope).filter(t=>['本批全部','整个项目','确认开始自动标注','预览本批自动标注'].includes(t)),['本批全部','整个项目']);
    assert.doesNotMatch(scope,/查看自动标注方案/);
    assert.match(chat({...card,guide:'method',mapping_intake_id:'batch'}),/按文件夹绑定类别/);
    const method=chat({...card,guide:'method'});
    assert.match(method,/自动筛选单波段阈值.*SAM 自动选区/);
    assert.doesNotMatch(method,/确认开始自动标注/);
    const ready=chat({...card,chat_method:'screen',trim:2});
    assert.match(ready,/向内剪边.*2 像素.*确认开始自动标注/);
    const task={status:'completed',operation:'start',scheme:'单波段',total:1,attempt:1,done:1,
      images:[{id:'cube',name:'image.hdr',ref:'auto'}],ready:1,errors:{}};
    assert.match(chat(null,task),/核对并保存 · 1 张/);
    assert.doesNotMatch(chat({...card,guide:'method'},task),/核对并保存/);
  });
  await t.test('completed imports stay at their original message, never pinned after a history reload', () => {
    const active = {...session.active, mapping_paused:true,
      annotation_brief:{...session.active.annotation_brief, remaining:0, saved:11}};
    const entries = [{event:'done',data:{content:'训练方案已更新'}}];
    const chat = (owner, history=entries) => render(Bar,{session:{...session,active:owner,state:{entries:history}}});
    assert.doesNotMatch(chat(active),/aria-label="数据接入"/);
    assert.match(chat(active,[{event:'done',data:{content:'导入完成',data_intake:intake}},...entries]),
      /配置预处理与训练.*训练方案已更新/s);
    assert.match(chat(session.active),/进入人工标注/);
    assert.match(chat({...active,current_intake:{...intake,annotation_retry:true}}),/重新接入标注/);
  });
  await t.test('mode selection and label creation', () => {
    const choose = card({stage:'choose_mode',imported_count:0});
    assert.deepEqual(buttons(beforeMore(choose)),['尚未标注','已有标注']);
    assert.match(choose,/<summary>更多操作<\/summary>.*检查目录中的标注文件.*取消本次导入/);
    assert.deepEqual(buttons(beforeMore(card())),['创建标签名','进入人工标注']);
    assert.match(card(),/更多操作.*预览本批自动标注.*补充标注文件/);
    const simple = card({}, {projectId:'p',sessionId:'s'});
    assert.deepEqual(buttons(beforeMore(simple)),['按文件夹绑定类别','创建标签名']);
    assert.doesNotMatch(simple,/建议标签|标签已确认|按标签查看|设置预期类别|再导一批/);
    assert.match(simple,/更多操作.*继续导入.*进入人工标注/);
    assert.deepEqual(buttons(beforeMore(card({}, {projectId:'p',sessionId:'s',mappingPaused:true}))),
      ['按文件夹绑定类别','创建标签名']);
    assert.match(beforeMore(card({labels},{projectId:'p',sessionId:'s',mappingRecorded:true})),/按文件夹绑定类别.*预览本批自动标注/);
    assert.doesNotMatch(card({}, {projectId:'p',sessionId:'s',mappingReview:true}),/继续导入|手动创建|创建标签|查看分类/);
    assert.match(beforeMore(card({issue_count:1})),/查看接入异常/);
    assert.doesNotMatch(card({label_form_open:true}),/更多操作|进入人工标注/);
  });
  await t.test('annotation, manual requests, mapping and training', () => {
    assert.deepEqual(buttons(beforeMore(card({labels}))),['预览本批自动标注','进入人工标注']);
    assert.deepEqual(buttons(beforeMore(card({}, {labelCount:3}))),['预览本批自动标注','进入人工标注']);
    assert.deepEqual(buttons(beforeMore(card({labels},{manualRequested:true}))),['进入人工标注']);
    assert.deepEqual(buttons(beforeMore(card({labels,ready_count:11}))),['配置预处理与训练']);
    assert.match(card({labels},{mappingReview:true}),/class="intake-more" open=""><summary>核对分类/);
    assert.match(card({labels,ready_count:1}),/更多操作.*配置预处理与训练/);
  });
  await t.test('the guide keeps its shortcuts folded during intake', () => {
    const html = render(Guide,{session,onFill(){}});
    assert.match(html,/下一步建议.*11 张.*<details class="guide-shortcuts"><summary>快捷操作<\/summary>.*预览自动标注.*进入人工标注/);
    assert.doesNotMatch(html.split('快捷操作')[0],/<button/);
    const entries = [{event:'done',data:{content:'进入工作台核对区域',step_count:1,data_intake:intake,task_result:'needs_input',annotation_target_cube_ids:['1']}}];
    const manual = {...session,state:{entries}};
    assert.match(render(Guide,{session:manual}),/直接在对话里编辑区域/);
    const beforeActions = beforeMore(render(Bar,{session:manual}));
    assert.deepEqual(buttons(beforeActions).filter(name=>name.includes('标注')),['进入人工标注']);
  });
  await t.test('a confirmed label plan has one set of follow-up actions', () => {
    const entries = [
      {event:'done',data:{data_intake:{...intake,stage:'choose_mode',imported_count:0},content:'选择标注情况'}},
      {event:'user',data:{content:'确认创建标签'}},
      {event:'step',data:{tool:'annotation.review',status:'ok',result_summary:{stage:'completed',kind:'labels'}}},
      {event:'done',data:{data_intake:{...intake,labels},content:'已新增 3 个标签'}},
    ];
    const html = render(Bar,{session:{...session,state:{entries}}});
    assert.doesNotMatch(html,/导入 0 张/);
    assert.equal(buttons(html).filter(name=>name==='进入人工标注').length,1);
    assert.equal(buttons(html).filter(name=>name.includes('自动标注')).length,1);
    assert.match(beforeMore(html),/按文件夹绑定类别/);
    assert.doesNotMatch(beforeMore(html),/预览自动标注|预览本批自动标注/);
  });
  await t.test('a blocked preview offers inspection without starting a task', () => {
    const card = {kind:'automatic',operation:'start',review_ref:'a'.repeat(32),blocked:true,workbench:[{id:'1',name:'图一'}]};
    const html = render(Review,{card,session});
    const blocked = {...session,active:{...session.active,annotation_card:card}};
    assert.match(render(Guide,{session:blocked}),/自动标注暂时无法启动/);
    assert.match(html,/在工作台核对图片.*图一.*调整方案与参考.*取消方案/);
    assert.doesNotMatch(html,/确认开始自动标注/);
    assert.equal(buttons(html).filter(name=>name==='使用人工参考样本提纯').length,1);
    const entries = [{event:'user',data:{content:'取消当前自动标注方案 #'+card.review_ref}}];
    const history = render(Bar,{session:{...session,state:{entries}}});
    assert.match(history,/取消当前自动标注方案/);
    assert.ok(!history.includes(card.review_ref));
  });
});
