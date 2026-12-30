import assert from 'node:assert/strict';
import test from 'node:test';
import {createElement} from 'react';
import {renderToStaticMarkup} from 'react-dom/server';
import {createServer} from 'vite';

test('running chats detach from the view without stopping or unlocking another request', async t=>{
  const server=await createServer({server:{middlewareMode:true,watch:null,hmr:false},appType:'custom'});
  try {
    const {default:useSession}=await server.ssrLoadModule('/src/components/assistant/useSession.ts');
    const {default:Sidebar}=await server.ssrLoadModule('/src/components/assistant/AssistantSidebar.tsx');
    const {agent}=await server.ssrLoadModule('/src/components/assistant/api.ts');
    agent.activateSession = async id => {
      assert.ok(id);
      return {session_id: id};
    };
    const detail=id=>({id,title:id,scope:{kind:'global'},boot_id:'boot',project_id:'p',
      created_at:'',updated_at:'',history_watermark:0,pending:null,request:null});
    await t.test('reopening a request uses its original timestamp and never invents elapsed time',async t=>{
      const {default:Status}=await server.ssrLoadModule('/src/components/assistant/RequestStatus.tsx');
      const origin=Date.parse('2026-12-28T05:56:39.000+00:00');
      let now=origin+50000;
      t.mock.method(Date,'now',()=>now);
      const render=requestStartedAt=>renderToStaticMarkup(createElement(Status,{session:{
        state:{busy:true},requestStartedAt,replyStream:{snapshot:()=>'',subscribe:()=>()=>{}}
      }}));
      assert.match(render(new Date(origin).toISOString()),/请求已用时 50.0 秒/);
      now+=17000;
      assert.match(render('2026-12-28T05:56:39.000000+00:00'),/请求已用时 67.0 秒/);
      assert.doesNotMatch(render(undefined),/reply-elapsed/);
      assert.doesNotMatch(render('invalid'),/reply-elapsed/);
      const detached=renderToStaticMarkup(createElement(Status,{session:{
        state:{busy:true},active:{request:{status:'running'}},stopError:'尚未确认',
        replyStream:{snapshot:()=>'',subscribe:()=>()=>{}}
      }}));
      assert.match(detached,/尚未确认/);
      assert.match(detached,/核对会话状态/);
    });
    await t.test('stop reconciles a terminal receipt from the original engine only',async()=>{
      for(const owner of ['old','different']){
        let session,reads=0;
        const request={request_id:'req',status:'running',boot_id:'old',created_at:new Date().toISOString()};
        agent.selectProject=async()=>({});
        agent.listSessions=async()=>({sessions:[{...detail('A'),request}],next_cursor:null});
        agent.getSession=async id=>({...detail(id),request:{...request,status:++reads===1?'running':'interrupted'}});
        agent.getHistory=async id=>({session_id:id,events:[],next_before:null});
        agent.cancelRequest=async id=>({...request,session_id:id,boot_id:owner,status:'interrupted'});
        function Probe(){session=useSession({enabled:true,generation:1,bootId:'boot'});return null;}
        renderToStaticMarkup(createElement(Probe));
        assert.ok(await session.changeProject('p'));
        await session.stop();
        assert.equal(reads,owner==='old'?2:1);
      }
    });
    await t.test('live tool progress follows each operation without creating result cards', async()=>{
      const {reduceChat,initialChat}=await server.ssrLoadModule('/src/components/assistant/sse.ts');
      let state=reduceChat(initialChat,{type:'send',content:'配置后预检'});
      for(const [tool,label,activity] of [['experiments.tables_list','查询'],['experiments.draft_update','保存'],
          ['experiments.history_list','查询实验记录'],['experiments.tables_list','兼容性','compatibility'],
          ['experiments.pairing_preview','中心取谱','center_replay'],
          ['preprocess.preview','试算'],['experiments.inspect','预检']]){
        state=reduceChat(state,{type:'events',streaming:true,events:[{event:'progress',data:{phase:'tool',tool,activity}}]});
        assert.ok(state.executing && state.phase.includes(label));
        assert.equal(state.entries.length,1);
      }
    });
    await t.test('ordinary replies leave earlier approval cards in place until session readback',async()=>{
      const {reduceChat,initialChat}=await server.ssrLoadModule('/src/components/assistant/sse.ts');
      const {default:MessageInput}=await server.ssrLoadModule('/src/components/assistant/MessageInput.tsx');
      for(const entry of [{event:'human_check',data:{check_id:'check'}},{event:'plan',data:{plan_id:'plan'}}]){
        let state=reduceChat(initialChat,{type:'events',events:[entry]});
        const html=renderToStaticMarkup(createElement(MessageInput,{session:{enabled:true,state,content:'',setContent(){}}}));
        assert.match(html,/可输入批准／拒绝，或直接自由提问/);
        assert.doesNotMatch(html,/disabled/);
        state=reduceChat(state,{type:'send',content:'光谱角是什么？'});
        state=reduceChat(state,{type:'events',events:[{event:'done',data:{content:'比较光谱方向。'}}]});
        assert.deepEqual(state.pending,entry.data);
        state=reduceChat(state,{type:'hydrate',entries:state.entries,pending:entry.data});
        assert.equal(state.busy,false);
        assert.deepEqual(state.entries[0].data,state.pending);
        assert.equal(reduceChat(state,{type:'hydrate',entries:state.entries,pending:null}).pending,null);
      }
    });
    await t.test('only genuinely empty sessions may be reused',async()=>{
      for(const stage of [undefined,'empty','experiment_archived','sampling_review']){
        let session,created=0;
        agent.selectProject=async()=>({});
        agent.listSessions=async()=>({sessions:[detail('A')],next_cursor:null});
        agent.getSession=async id=>({...detail(id),title:'',workflow_state:stage?{stage}:undefined});
        agent.getHistory=async id=>({session_id:id,events:[],next_before:null});
        agent.createSession=async()=>{created++;return detail('B');};
        function Probe(){session=useSession({enabled:true,generation:1,bootId:'boot'});return null;}
        renderToStaticMarkup(createElement(Probe));
        assert.ok(await session.changeProject('p'));
        session.startNew();
        await new Promise(setImmediate);
        assert.equal(created,stage&&stage!=='empty'?1:0,stage);
      }
    });
    await t.test('live CSV receipts move the next message only for the current request',async()=>{
      for(const mode of ['normal','late','other-project','stale','activate','history']){
        let session,rid,release;
        const activations=[],sent=[];
        const link={event:'step',data:{seq:3,status:'ok',tool:'experiments.csv_training_created',
          result_summary:{target_session_id:'B',revision:2,table_id:'table'}}};
        agent.selectProject=async()=>({});
        agent.listSessions=async()=>({sessions:[detail('A')],next_cursor:null});
        agent.activateSession=async id=>{
          activations.push(id);
          if(mode==='activate' && id==='B')throw Error('offline');
          return {session_id:id};
        };
        agent.getHistory=async id=>({session_id:id,events:id==='A'?[{kind:'step',payload:link.data,
          request_id:rid??'earlier',seq:3}]:[],next_before:null});
        agent.getSession=async id=>({...detail(id),project_id:mode==='other-project'&&id==='B'?'other':'p',
          request:rid && id==='A'?{request_id:mode==='stale'?'old':rid,status:'completed'}:null,
          workflow_state:{training_draft:{active:true,revision:2}}});
        agent.sendMessage=async(id,body)=>{
          sent.push(id);
          if(sent.length!==1)return {events:[]};
          rid=body.request_id;
          if(mode==='late')await new Promise(resolve=>{release=resolve;});
          return {events:[link,{event:'done',data:{content:'已核对'}}]};
        };
        function Probe(){session=useSession({enabled:true,generation:1,bootId:'boot'});return null;}
        renderToStaticMarkup(createElement(Probe));
        await session.changeProject('p');
        assert.deepEqual(activations,['A']);
        if(mode==='history')continue;
        const pending=session.request({content:'普通消息'});
        if(mode==='late'){
          await new Promise(setImmediate);
          await session.switchSession('C');
          release();
        }
        await pending;
        assert.deepEqual(sent,['A']);
        if(mode==='normal'){
          await session.request({content:'继续改参'});
          assert.deepEqual(sent,['A','B']);
          await session.switchSession('A');
          assert.deepEqual(activations,['A','B','A']);
        }else if(mode==='activate'){
          assert.deepEqual(activations,['A','B']);
          await session.switchSession('A');
          assert.deepEqual(activations,['A','B']);
        }
        else assert.deepEqual(activations,mode==='late'?['A','C']:['A']);
      }
    });
    await t.test('CSV creation follows the selected project and protects the original draft', async()=>{
      const action={kind:'csv_start_training',table_id:'same-table'};
      const replacement={...action,revision:2,test_table_id:'external'};
      const draft={training_draft:{active:true,revision:2,run_status:'idle'},study:{preview_pending:true}};
      async function setup(workflow=draft, initial='A'){
        let session;
        const created=[],sent=[];
        agent.selectProject=async()=>({});
        agent.listSessions=async()=>({sessions:initial?[detail(initial)]:[],next_cursor:null});
        agent.createSession=async body=>{created.push(body);return detail('B');};
        agent.activateSession=async id=>({session_id:id});
        agent.getHistory=async id=>({session_id:id,events:[],next_before:null});
        agent.getSession=async id=>({...detail(id),workflow_state:id==='A'?workflow:{}});
        agent.sendMessage=async(id,{ui_action})=>{sent.push([id,ui_action]);return {events:[]};};
        function Probe(){session=useSession({enabled:true,generation:1,bootId:'boot'});return null;}
        renderToStaticMarkup(createElement(Probe));
        await session.changeProject('p');
        return {session,created,sent,send:(ui_action=action)=>session.request({ui_action})};
      }
      const {session,created,sent,send}=await setup();
      const files=[{path:'keep.csv',directory:false}];
      session.editComposer('unfinished');
      session.replaceAttachments(files);
      await Promise.all([send(),send()]);
      assert.deepEqual(sent,[['B',action]]);
      assert.deepEqual(created.map(c=>c.project_id),['p']);
      assert.deepEqual(session.attachmentsRef.current,[]);
      await session.switchSession('A');
      assert.deepEqual(session.attachmentsRef.current,files);
      const profile={kind:'data_profile_run',source_kind:'project_csv',table_id:'other'};
      await send(profile);
      await send(replacement);
      assert.deepEqual(sent.slice(1),[['A',profile],['A',replacement]]);
      assert.equal(created.length,1);
      for(const initial of ['A',null]){
        const first=await setup({},initial);
        await first.send();
        assert.deepEqual(first.sent,[[initial??'B',action]]);
        assert.equal(first.created.length,initial?0:1);
      }
      const closed=await setup({training_draft:{active:false,run_status:'idle'}});
      await closed.send();
      assert.deepEqual(closed.sent,[['B',action]]);
      const archived=await setup({stage:'experiment_archived',latest_experiment_id:'history'});
      await archived.send();
      assert.deepEqual(archived.sent,[['A',action]]);
      for(const fail of ['create','activate','missing','project','busy','occupied','wrong-id','boot','history']){
        const probe=await setup();
        if(fail==='create')agent.createSession=async()=>{throw Error('offline');};
        if(fail==='activate')agent.activateSession=async()=>{throw Error('offline');};
        if(fail==='missing')agent.activateSession=async id=>{
          if(id==='B')throw {error:'SESSION_NOT_FOUND'};
          return {session_id:id};
        };
        if(fail==='wrong-id')agent.createSession=async()=>detail('A');
        if(fail==='boot')agent.getSession=async id=>({...detail(id),boot_id:'old'});
        if(fail==='history')agent.getHistory=async()=>({session_id:'A',events:[]});
        if(fail==='project')agent.getSession=async id=>({...detail(id),project_id:'other'});
        if(fail==='busy')agent.getSession=async id=>({...detail(id),request:{status:'running'}});
        if(fail==='occupied')agent.getSession=async id=>({...detail(id),workflow_state:draft});
        await probe.send();
        assert.deepEqual(probe.sent,[],fail);
      }
      const retry=await setup();
      const keys=[];
      agent.createSession=async ({request_id})=>{
        keys.push(request_id);
        if(keys.length===1)throw Error('response lost');
        return detail('B');
      };
      await retry.send();
      await retry.send();
      assert.ok(keys[0] && keys[0]===keys[1]);
      assert.deepEqual(retry.sent,[['B',action]]);
      const failed=await setup();
      agent.activateSession=async id=>({session_id:'wrong'});
      await failed.send();
      assert.deepEqual(failed.sent,[]);
      agent.activateSession=async id=>({session_id:id});
      await failed.session.switchSession('A');
      await failed.send();
      assert.equal(failed.created[0].request_id,failed.created[1].request_id);
      assert.deepEqual(failed.sent,[['B',action]]);
      const stale=await setup({});
      agent.getSession=async id=>({...detail(id),workflow_state:draft});
      await stale.send();
      assert.deepEqual(stale.sent,[]);
      const approval=await setup();
      agent.getSession=async id=>({...detail(id),pending:{plan_id:'approval'},workflow_state:draft});
      await approval.session.refreshSession();
      await approval.send();
      assert.deepEqual([approval.created,approval.sent],[[],[]]);
      const locked=await setup();
      agent.getSession=async id=>({...detail(id),workflow_state:draft,workflow_actions:{objects:[
        {domain:'training',kind:'entry',reference:'csv',actions:[{action:'prepare',phase:'blocked'}]}]}});
      await locked.session.refreshSession();
      await locked.send();
      assert.deepEqual([locked.created,locked.sent],[[],[]]);
      const late=await setup();
      const oldClick=late.session.sendAction;
      let release;
      agent.createSession=()=>new Promise(resolve=>{release=resolve;});
      const switching=late.send();
      assert.equal(await late.session.changeProject('q'),false);
      release(detail('B'));
      await switching;
      agent.listSessions=async()=>({sessions:[],next_cursor:null});
      await late.session.changeProject('q');
      await oldClick(action);
      assert.deepEqual(late.sent,[['B',action]]);
    });
    await t.test('selecting a table without a chat uses one global session and preserves pending attachments', async()=>{
      let session;
      const requests=[],created=[];
      agent.selectProject=async()=>({});
      agent.listSessions=async()=>({sessions:[],next_cursor:null});
      agent.getSession=async id=>detail(id);
      agent.getHistory=async id=>({session_id:id,events:[],next_before:null});
      agent.createSession=async body=>{created.push(body);return detail('current');};
      agent.sendMessage=async(id,body)=>{requests.push({id,body});return {events:[]};};
      function Probe(){session=useSession({enabled:true,generation:1,bootId:'boot'});return null;}
      renderToStaticMarkup(createElement(Probe));
      await session.changeProject('p');
      const files=[{path:'keep.csv',directory:false}];
      session.replaceAttachments(files);
      const ui_action={kind:'inference_from_csv',table_id:'table',model_id:'selected'};
      await session.sendAction(ui_action);
      assert.equal(created.length,1);
      assert.deepEqual(created[0].scope,{kind:'global'});
      assert.equal(created[0].project_id,'p');
      assert.equal(requests.length,1);
      assert.equal(requests[0].id,'current');
      assert.deepEqual(requests[0].body,{ui_action,request_id:requests[0].body.request_id});
      assert.deepEqual(session.attachmentsRef.current,files);
      assert.equal(await session.ensureSession(),'current');
      assert.equal(created.length,1);
      await session.changeProject('q');
      assert.deepEqual(session.attachmentsRef.current,[]);
    });
    await t.test('published tables refresh counts quietly once per sampling result or confirmed import',async t=>{
      const {notifySamplingSuccess}=await server.ssrLoadModule('/src/components/assistant/SamplingCard.tsx');
      const events=[],seen=new Set();
      let session,reads=0;
      agent.selectProject=async()=>({});
      agent.listSessions=async()=>({sessions:[detail('A')],next_cursor:null});
      agent.getSession=async()=>detail('A');
      agent.listProjects=async()=>{reads++;return {projects:[]};};
      function Probe(){session=useSession({enabled:true,generation:1,bootId:'boot'});return null;}
      renderToStaticMarkup(createElement(Probe));
      assert.ok(await session.changeProject('p'));
      const previous=globalThis.window;
      globalThis.window=new EventTarget();
      t.after(()=>{if(previous===undefined)delete globalThis.window;else globalThis.window=previous;});
      window.addEventListener('spectrumagent:spectral-tables-changed',e=>events.push(e.detail));
      for(const status of ['running','failed','succeeded','succeeded'])
        notifySamplingSuccess({status,table_id:'sample'},seen,session.tableSaved);
      assert.equal(reads,1);
      for(const stage of ['review','imported']){
        const event={event:'step',data:{tool:'experiments.csv_import_presentation',status:'ok',result_summary:{stage,table_id:'csv'}}};
        agent.sendMessage=async(id,body,receive)=>{receive(event);return {events:[event]};};
        await session.sendAction({kind:'csv_import_confirm',operation_ref:'op',review_token:'token'});
      }
      assert.equal(reads,2);
      assert.deepEqual(events,[{projectId:'p',id:'sample'},{projectId:'p',id:'csv'}]);
      agent.listProjects=async()=>{throw Error('offline');};
      await session.refreshProjectCounts();
    });
    await t.test('typed aliases are pinned to the submitting session and a late reply cannot send in another chat',async()=>{
      let session,release;
      const sent=[];
      agent.getSession=async id=>detail(id);
      agent.getHistory=async id=>({session_id:id,events:[],next_before:null});
      agent.listSessions=async()=>({sessions:[detail('A')],next_cursor:null});
      agent.selectProject=async()=>({});
      agent.sendMessage=async(id,body)=>{sent.push([id,body]);return {events:[]};};
      const row={alias:'模型1',kind:'model',id:'a',version:'one'};
      const page={session_id:'A',project_id:'p',items:[row]};
      agent.objects=()=>new Promise(resolve=>{release=resolve;});
      function Probe(){session=useSession({enabled:true,generation:1,bootId:'boot'});return null;}
      renderToStaticMarkup(createElement(Probe));
      assert.ok(await session.changeProject('p'));
      const text='🔎 @模型1';
      session.editComposer(text);
      const pending=session.submitComposer(text);
      assert.ok(await session.switchSession('B'));
      release(page);
      await pending;
      assert.deepEqual(sent,[]);
      assert.ok(await session.switchSession('A'));
      agent.objects=async()=>page;
      await session.submitComposer(text);
      assert.equal(sent.length,1);
      assert.equal(sent[0][0],'A');
      assert.deepEqual(sent[0][1].references,[{...row,position:2}]);
    });
    await t.test('repeated failed sends preserve both attachment sets and the text being edited',async()=>{
      let session,fail;
      agent.getSession=async id=>detail(id);
      agent.getHistory=async id=>({session_id:id,events:[],next_before:null});
      agent.listSessions=async()=>({sessions:[detail('A')],next_cursor:null});
      agent.selectProject=async()=>({});
      agent.sendMessage=()=>new Promise((_,reject)=>{fail=reject;});
      function Probe(){session=useSession({enabled:true,generation:1,bootId:'boot'});return null;}
      renderToStaticMarkup(createElement(Probe));
      assert.ok(await session.changeProject('p'));
      const files=['one','two','three'].map(name=>[{path:name+'.csv',name:name+'.csv',directory:false}]);
      session.editComposer('one');
      session.replaceAttachments(files[0]);
      for(const [i,text] of ['one','two'].entries()){
        const sending=session.submitComposer(text);
        await new Promise(setImmediate);
        session.editComposer(i?'three':'two');
        session.replaceAttachments(files[i+1]);
        fail({pre_execution:true});
        await sending;
      }
      assert.deepEqual(session.attachmentsRef.current,files[2]);
      assert.ok(await session.switchSession('B'));
      assert.deepEqual(session.attachmentsRef.current,[]);
      assert.ok(await session.switchSession('A'));
      for(const set of files){
        session.restoreUnsent();
        assert.deepEqual(session.attachmentsRef.current,set);
      }
    });
    for(const create of [false,true])await t.test(create?'new session, old stream fails':'switch, old stream succeeds',async()=>{
      let session,stops=0,imports=0,archiveCalls=0;
      const streams=[],reads=[],history=[];
      agent.getSession=async id=>{reads.push(id);return detail(id);};
      agent.getHistory=async id=>{history.push(id);return {session_id:id,events:[],next_before:null};};
      agent.listSessions=async()=>({sessions:[detail('A')],next_cursor:null});
      agent.selectProject=async()=>({});
      agent.createSession=async()=>detail('B');
      agent.cancelRequest=async()=>{stops++;};
      agent.archiveSession=async()=>{archiveCalls++;};
      agent.sendMessage=(id,body,receive,allowed)=>new Promise((resolve,reject)=>streams.push({id,receive,allowed,resolve,reject}));
      function Probe(){
        session=useSession({enabled:true,generation:1,bootId:'boot',onCatalogChanged:async()=>{imports++;}});
        return null;
      }
      renderToStaticMarkup(createElement(Probe));
      assert.ok(await session.changeProject('p'));
      const a=session.request({content:'A'});
      await new Promise(setImmediate);
      if(create){session.startNew();await new Promise(setImmediate);}
      else assert.ok(await session.switchSession('B'));
      assert.equal(streams[0].allowed(),true);
      assert.equal(await session.changeProject('other'),false);
      assert.equal(await session.archiveSession('A'),false);
      const b=session.request({content:'B'});
      await new Promise(setImmediate);
      assert.deepEqual(streams.map(s=>s.id),['A','B']);
      const event={event:'step',data:{tool:'datasets.import',status:'ok',result_summary:{status:'imported',dataset_count:1}}};
      streams[0].receive(event);
      if(create)streams[0].reject(new Error('late A'));
      else streams[0].resolve({events:[event]});
      await a;
      await new Promise(setImmediate);
      assert.equal(imports,1);
      assert.deepEqual(reads,['A','B','A']);
      assert.deepEqual(history,['A','B']);
      await session.request({content:'no duplicate B'});
      assert.equal(streams.length,2);
      assert.ok(streams[1].allowed());
      streams[1].resolve({events:[]});
      await b;
      assert.ok(await session.switchSession('A'));
      assert.deepEqual(history,['A','B','B','A']);
      assert.equal(stops+archiveCalls,0);
      const html=renderToStaticMarkup(createElement(Sidebar,{sessionButtonsDisabled:true,session:{
        ...session,projectId:'p',projects:[{id:'p',name:'Project'}],sessionControlsDisabled:true,sessionSwitchDisabled:false,
        sessions:[{...detail('A'),request:{status:'running'}},detail('B')]}}));
      assert.match(html,/执行中/);
      assert.match(html,/<select aria-label="当前项目"[^>]*disabled/);
      assert.match(html.match(/<button\b[^>]*>(?:(?!<\/button>)[\s\S])*管理项目<\/button>/)[0],/^<button[^>]*disabled/);
      assert.match(html,/aria-label="移除 A"[^>]*disabled/);
      assert.doesNotMatch(html,/aria-label="移除 B"[^>]*disabled|class="agent-session-open"[^>]*disabled|side-new-session"[^>]*disabled/);
    });
  }finally{await server.close();}
});
