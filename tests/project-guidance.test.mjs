import assert from 'node:assert/strict';
import test from 'node:test';
import { createElement } from 'react';
import { renderToStaticMarkup } from 'react-dom/server';
import { createServer } from 'vite';

test('project guidance distinguishes shared data, individual chats and unverified counts', async t => {
  const server = await createServer({server: {middlewareMode: true, watch: null, hmr: false}, appType: 'custom'});
  try {
    const {default: useSession} = await server.ssrLoadModule('/src/components/assistant/useSession.ts');
    const {default: Scope, currentProjectName} = await server.ssrLoadModule('/src/components/assistant/SessionScope.tsx');
    const {default: S01} = await server.ssrLoadModule('/src/screens/S01.tsx');
    const {default: Welcome} = await server.ssrLoadModule('/src/components/assistant/ProjectWelcome.tsx');
    const {default: Intake} = await server.ssrLoadModule('/src/components/assistant/DataIntakeCard.tsx');
    let baseline;
    function Probe() {baseline = useSession({enabled: true, generation: 1}); return null;}
    renderToStaticMarkup(createElement(Probe));
    const session = {...baseline, projectId: 'eggs', catalogPhase: 'ready',
      projects: [{id: 'eggs', name: '鸡蛋'}, {id: 'plastic', name: '塑料'}],
      records: Array.from({length: 8}, (_, id) => ({id: String(id)})),
      active: {id: 'chat', project_id: 'eggs', project_name: '鸡蛋', title: '基线分类', total_members: 52},
    };

    await t.test('catalog counts belong to the project, not the selected image or an old session snapshot', () => {
      const html = renderToStaticMarkup(createElement(Scope, {session}));
      assert.match(html, /数据集 <b>8<\/b>/);
      assert.match(html, /光谱表 <b>0<\/b>/);
      assert.doesNotMatch(html, /<b>52</);
      for (const catalogPhase of ['idle', 'loading', 'error']) {
        const pending = renderToStaticMarkup(createElement(Scope, {session: {...session, catalogPhase}}));
        assert.match(pending, /数据集 <b>—<\/b>/);
        if (catalogPhase === 'error') assert.match(pending, /数据集数量暂时无法读取/);
        assert.doesNotMatch(pending, /8 个数据集|52 个数据集/);
      }
      const empty = renderToStaticMarkup(createElement(Scope, {session: {...session, active: null, records: []}}));
      assert.match(empty, /数据集 <b>0<\/b>/);
      const compact = renderToStaticMarkup(createElement(Scope, {session, compact: true}));
      assert.match(compact, /项目：鸡蛋/);
      assert.doesNotMatch(compact, /<select|<button/);
      assert.equal(currentProjectName({...session, active: {...session.active, project_id: 'plastic', project_name: '塑料'}}), '鸡蛋');
    });

    await t.test('the project encloses the chat list and remains visible throughout an existing conversation', () => {
      const existing = {...session, state: {...session.state, entries: [{event: 'user', data: {content: '继续'}}]}};
      const html = renderToStaticMarkup(createElement(S01, {session: existing}));
      const selector = html.indexOf('aria-label="当前项目"');
      assert.ok(selector >= 0 && selector < html.indexOf('aria-label="本项目的历史对话"'));
      assert.match(html, /新建对话/);
      assert.match(html, /项目内共享数据、标签、配方、实验和模型/);
      assert.match(html, /新对话单独保存消息和方案，无需重复导入数据/);
      assert.match(html, /当前对话：基线分类/);
      assert.match(html, /class="conversation-header"/);
      assert.doesNotMatch(html, /新建全局会话|开始本项目的对话|今天想分析什么数据|class="welcome-tasks"/);
      const fresh = renderToStaticMarkup(createElement(S01, {session: {...session, active: null}}));
      assert.match(fresh, /开始本项目的对话/);
      assert.match(fresh, /class="assistant-s01-left".*class="assistant-s01-mid".*data-welcome="true".*class="assistant-s01-right"/s);
      assert.match(fresh, /今天想分析什么数据？.*正在读取项目概况.*项目 · 鸡蛋/s);
      assert.match(fresh, /<button[^>]*>历史与模型<\/button>/);
      for (const page of [fresh,html]) {
        assert.doesNotMatch(page, /class="assistant-heading"|project-start-steps|本项目历史与模型|class="agent-avatar"/);
        assert.match(page,/class="assistant-bar assistant-conversation".*class="welcome-brand".*src="\/spectrum.svg"/s);
        assert.match(page,/当前操作项目：鸡蛋.*项目 · 鸡蛋/s);
        assert.match(page,/type="submit" form="assistant-compose-form"/);
        if(page===fresh)assert.match(page,/Enter 发送.*Shift .* Enter 换行/s);
        else assert.doesNotMatch(page,/class="welcome-keys"/);
        assert.equal((page.match(/id="assistant-message"/g) ?? []).length,1);
        const id = page.match(/<div id="([^"]+)" popover="auto" class="welcome-sources"/)[1];
        assert.equal(page.match(/class="welcome-add"[^>]*popoverTarget="([^"]+)"/)[1],id);
      }
    });

    await t.test('per-turn work trace preserves request boundaries, duration and partial outcomes',async()=>{
      const {workByReply,displayTime} = await server.ssrLoadModule('/src/components/assistant/workTrace.ts');
      const {WorkTrace} = await server.ssrLoadModule('/src/components/assistant/MessageHeader.tsx');
      const user=requestId=>({event:'user',requestId,data:{content:'检查项目'},at:1000});
      const step=(requestId,tool,status,result_summary={},model_activity=false)=>
        ({event:'step',requestId,data:{seq:1,tool,status,result_summary,model_activity}});
      const entries=[user('a'),step('a','workspace.current','ok',{sample_count:14,internal:'sensitive'},true),
        {event:'done',requestId:'a',at:63500,data:{content:'已读取',step_count:1}},
        user('b'),step('b','automatic.plan','rejected'),{event:'error',requestId:'b',data:{code:'REQUEST_STOPPED'}},
        user('c'),step('c','annotation.review','ok',{stage:'submitted',kind:'automatic',total:18})];
      const {replies,tail}=workByReply(entries);
      assert.deepEqual([...replies.keys()],[2,5]);
      const render=trace=>renderToStaticMarkup(createElement(WorkTrace,{trace}));
      assert.match(render(replies.get(2)),/工作过程.*2.*1 分 2 秒.*分析请求.*核对项目数据.*14 张/s);
      assert.doesNotMatch(render(replies.get(2)),/sensitive|18 张|未通过/);
      assert.match(render(replies.get(5)),/需注意.*未通过校验/s);
      assert.doesNotMatch(render(replies.get(5)),/分析请求|14 张/);
      assert.match(render(tail),/18 张.*已提交/s);
      assert.equal(displayTime(100),'不到 1 秒');
      assert.equal(workByReply([entries[1],entries[5]]).replies.size,0);
      assert.equal(workByReply([{event:'done',data:{content:'你好',step_count:0}}]).replies.size,0);
    });

    await t.test('stream completion hides live status during refresh and stops show recorded steps',async()=>{
      const {default:AssistantBar}=await server.ssrLoadModule('/src/components/assistant/AssistantBar.tsx');
      const {initialChat,reduceChat}=await server.ssrLoadModule('/src/components/assistant/sse.ts');
      const render=state=>renderToStaticMarkup(createElement(AssistantBar,{session:{...session,state}}));
      const started=reduceChat(initialChat,{type:'send',content:'看一下项目',requestId:'first',at:1000});
      const active=reduceChat(started,{type:'events',requestId:'first',streaming:true,events:[
        {event:'step',data:{seq:1,tool:'workspace.current',status:'ok',result_summary:{sample_count:4}}},
        {event:'progress',data:{phase:'model'}}]});
      assert.match(render(active),/reply-live.*核对项目数据.*正在分析请求/s);
      const stopped=reduceChat(active,{type:'events',requestId:'first',streaming:true,at:5000,
        events:[{event:'error',data:{code:'REQUEST_STOPPED',detail:'停止'}}]});
      const html=render(stopped);
      assert.match(html,/工作过程.*4 秒.*4 张.*已停止/s);
      assert.doesNotMatch(html,/reply-live/);
      assert.equal(reduceChat(stopped,{type:'events',events:[]}).delivered,undefined);
    });

    await t.test('ordinary replies stay quiet while confirmations keep their status and attachment picker', async () => {
      const {default: AssistantBar} = await server.ssrLoadModule('/src/components/assistant/AssistantBar.tsx');
      const entries = [
        {event:'user',data:{content:'查看已导入的数据'}},
        {event:'done',data:{content:'共 8 张图片',step_count:0,reply_status:'replied'}},
        {event:'user',data:{content:'创建标签：PP'}},
        {event:'done',data:{content:'请核对标签名称',step_count:0,reply_status:'needs_confirmation'}},
      ];
      const html=renderToStaticMarkup(createElement(AssistantBar,{session:{...session,canSend:true,state:{...session.state,entries}}}));
      assert.match(html,/共 8 张图片.*SpectrumAgent.*需要你确认.*请核对标签名称/s);
      assert.doesNotMatch(html,/已回复|编排助手|本项目历史与模型/);
      assert.match(html,/选择目录导入数据.*选择文件.*继续提问.*添加数据/s);
    });

    await t.test('welcome shortcuts preserve the draft and do not submit a job or clear existing data', async () => {
      const actions = [];
      const {nextStep}=await server.ssrLoadModule('/src/components/assistant/ProjectWelcome.tsx');
      const props={session:{...session,content:'已有草稿'},onContinue:()=>actions.push('resume'),
        onReview:kind=>actions.push(kind),onTables:()=>actions.push('tables'),onResult:row=>actions.push(row?.id??'overview'),onSelectTraining:()=>actions.push('select')};
      const step=(inventory={},items=[],active=0)=>nextStep(props,{tables:[],saved:0,unfinished:0,...inventory},{items,counts:{active}});
      step().click();
      step({},[{id:'task',status:'running'}],1).click();
      assert.equal(props.session.content,'已有草稿');
      props.session={...session,activeSessionId:'chat',records:[],sendAction:action=>actions.push(action)};
      assert.equal(step().label,'导入数据');
      for(const has_target of [true,false]) step({tables:[{id:'csv',storage_kind:'csv_v3',has_target}]}).click();
      props.session.records=session.records;
      assert.equal(step({unfinished:8}).label,'开始标注');
      assert.equal(step({unfinished:2,saved:6}).note,'已保存 6 / 8 张');
      step({saved:8,trainable:true}).click();
      step({},[{kind:'experiment',id:'model',status:'succeeded'}]).click();
      step({},[{kind:'inference',id:'result',status:'succeeded'}]).click();
      const draft={revision:2,active:true,run_status:'idle'};
      props.session.active={...session.active,workflow_state:{training_draft:draft}};
      step().click();
      assert.deepEqual(actions,['resume','task',{kind:'csv_start_training',table_id:'csv'},
        {kind:'inference_from_csv',table_id:'csv'},'select','model','result','training']);
      const workflow=props.session.active.workflow_state;
      workflow.study={study_id:'preview',preview_pending:true};
      workflow.inference=draft;
      step().click();
      workflow.study.preview_pending=false;
      step().click();
      const rendered=renderToStaticMarkup(createElement(Welcome,{...props,conversationTitle:'继续'}));
      assert.match(rendered,/查看推理方案/);
      assert.match(rendered,/查看训练方案/);
      props.session.active={...session.active,workflow_state:{inference:{...draft,active:false}}};
      props.session.pendingAttachments=[{path:'keep.csv'}];
      step().click();
      assert.equal(props.session.pendingAttachments[0].path,'keep.csv');
      props.session.pendingAttachments=[];
      const old={kind:'experiment',status:'succeeded',id:'old',created_at:'2026-01-01'};
      const csv={id:'new',storage_kind:'csv_v3',name:'新表',created_at:'2026-01-02',has_target:true};
      props.session.openAnnotationOverview=()=>actions.push('annotate');
      step({unfinished:2,saved:6},[old]).click();
      step({tables:[csv]},[old]).click();
      step({tables:[{...csv,created_at:'2025-01-01'}]},[old]).click();
      step({},[old,{...old,id:'other'}]).click();
      step({},[{id:'registered',status:'registered'}],1).click();
      step({},[{id:'queued',status:'queued'},{id:'more',status:'registered'}],2).click();
      const page={items:Array(50).fill(old),counts:{active:1},single_active:{kind:'experiment_task',id:'51'}};
      nextStep(props,{tables:[]},page).click();
      delete page.single_active;
      nextStep(props,{tables:[]},page).click();
      assert.deepEqual(actions.slice(8),['study','inference','resume','annotate',{kind:'csv_start_training',table_id:'new'},'old','overview','registered','overview','51','overview']);
      const unknown=nextStep(props,{tables:[csv]},{items:[],counts:{active:0,succeeded:1}});
      assert.equal(unknown.label,'查看项目光谱表');
      unknown.click();
      assert.equal(actions.at(-1),'tables');
      assert.equal(step().label,'查看项目数据');
      props.session.active={...session.active,workflow_state:{training_draft:draft},workflow_actions:{objects:[]}};
      assert.doesNotMatch(step().label,/方案/);
      props.session.active={...session.active,project_id:'other',workflow_actions:null};
      assert.doesNotMatch(step().label,/方案/);
      const html=renderToStaticMarkup(createElement(Welcome,{session:{...session,catalogPhase:'error'}}));
      assert.match(html,/项目概况读取失败/);
      assert.doesNotMatch(html,/>导入数据</);
    });

    await t.test('a restored intake, request error or busy session keeps the conversation visible', async () => {
      const {default: AssistantBar} = await server.ssrLoadModule('/src/components/assistant/AssistantBar.tsx');
      for (const patch of [
        {state:{...session.state,busy:true}},
        {state:{...session.state,error:'请求失败'}},
        {activeSessionId:'chat',active:{...session.active,current_intake:{stage:'choose_mode',id:'a',image_names:['plastic'],annotation_names:[]}}},
      ]) {
        const html=renderToStaticMarkup(createElement(AssistantBar,{session:{...session,...patch}}));
        assert.doesNotMatch(html,/data-welcome="true"/);
        assert.match(html,/class="assistant-content assistant-messages"/);
        if (patch.active) assert.match(html,/尚未标注/);
      }
    });

    await t.test('intake cards identify their parent project even when showing a historical record', () => {
      const card = {id: 'intake', stage: 'choose_mode', image_names: ['test'], annotation_names: [], classes: []};
      const html = renderToStaticMarkup(createElement(Intake, {card, active: false, enabled: true,
        projectName: '鸡蛋', send() {}, edit() {}}));
      assert.match(html, /class="intake-meta".*项目 · 鸡蛋/);
      assert.match(html, /历史导入记录，操作已停用/);
    });
  } finally {await server.close();}
});
