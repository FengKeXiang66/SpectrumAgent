import assert from 'node:assert/strict';
import test from 'node:test';
import { createElement } from 'react';
import { renderToStaticMarkup } from 'react-dom/server';
import { createServer } from 'vite';
import { createDatasetActions } from '../src/components/datasets/actions.ts';
import { createSettingsForm } from '../src/components/settings/form.ts';

const config = { base_url:'https://mock.invalid/v1', model:'mock', egress_enabled:true,
  temperature:'0.25', max_tokens:'128', timeout_ms:'1200', has_key:true };

test('only a fresh composer edit followed by submission runs a local command', async () => {
  const server = await createServer({server:{middlewareMode:true, watch:null, hmr:false}, appType:'custom'});
  try {
    const {default:useSession} = await server.ssrLoadModule('/src/components/assistant/useSession.ts');
    const {agent} = await server.ssrLoadModule('/src/components/assistant/api.ts');
    const {settings} = await server.ssrLoadModule('/src/components/settings/settings-forward.ts');
    const {annotations} = await server.ssrLoadModule('/src/components/annotation/api.ts');
    const writes = [], records = [], sends = [];
    const id = crypto.randomUUID(), project = crypto.randomUUID(), secret = crypto.randomUUID();
    const detail = {id, title:'', created_at:'', updated_at:'', boot_id:'boot', scope:{kind:'global'},
      pending:null, request:null, history_watermark:0};
    const history = {session_id:id, events:[], next_before:null};
    Object.assign(agent, {
      selectProject:async project_id => ({current_project_id:project_id}),
      listSessions:async () => ({sessions:[], next_cursor:null}),
      createSession:async () => detail, activateSession:async () => ({session_id:id}),
      getSession:async () => detail, getHistory:async () => history,
      recordLocalExchange:async (_, body) => { records.push(body); return history; },
      sendMessage:async (_, body) => {
        sends.push(body);
        return {events:[{event:'done',data:{content:'关闭外发',step_count:0}}]};
      },
    });
    annotations.projects = async () => [{id:project}];
    Object.assign(settings, {
      getLLM:async () => config, putLLM:async body => writes.push(body),
      putKey:async value => {
        writes.push({keyMatches:value===secret});
        if (value===secret) throw {error:'SAVE_FAILED',detail:secret};
      },
      getProjectPaths:async () => ({source_path:'source',output_root:'output'}),
      putProjectPaths:async (target, body) => {
        writes.push({target,...body});
        return {output_enabled:true,data_root:secret};
      },
    });
    let session;
    function Probe() { session=useSession({enabled:true,generation:1,bootId:'boot'}); return null; }
    renderToStaticMarkup(createElement(Probe));
    await session.changeProject(project);
    await session.request({content:'介绍工作台'});
    for (const text of ['关闭外发','设置模型为changed','设置API KEY为'+secret,
      '设置接口地址为https://new.invalid','设置数据源为'+secret,'选择输出目录']) {
      await session.request({content:text},{preserveComposer:true});
      session.setContent(text);
      await session.submitComposer(text);
      session.editComposer(text+'!');
      await session.submitComposer(text+'!');
    }
    assert.equal(writes.length,0);
    assert.equal(records.length,0);
    assert.equal(sends.length,1);
    for (const text of ['关闭外发','设置模型为changed','设置接口地址为https://new.invalid',
      '设置数据源为'+secret,'设置输出目录为数据源旁','设置API KEY为test','设置API KEY为'+secret]) {
      session.editComposer('');
      session.editComposer(text);
      await session.request({content:text}); // generic request cannot consume a typed command
      await session.submitComposer(text);
      await session.submitComposer(text); // replay without another edit
    }
    assert.equal(writes.length,7);
    assert.deepEqual(writes.slice(0,3),[{...config,egress_enabled:false},{...config,model:'changed'},
      {...config,base_url:'https://new.invalid'}]);
    assert.deepEqual(writes.slice(3,5),[{target:project,source_path:secret,output_root:'output'},
      {target:project,source_path:'source',output_root:'数据源旁'}]);
    assert.deepEqual(writes.slice(5),[{keyMatches:false},{keyMatches:true}]);
    assert.equal(records.length,7);
    assert.equal(records.at(-1).failed,true);
    assert.equal(sends.length,1);
    assert.ok(!JSON.stringify([records,sends]).includes(secret));
    assert.ok(!JSON.stringify(records).includes('new.invalid'));
  } finally { await server.close(); }
});

test('settings panel retains a blank key and masks failed replacement', async () => {
  const secret=crypto.randomUUID();
  let values, keys=0, checks=0;
  const form=createSettingsForm({
    getLLM:async () => config, putLLM:async fields => ({...fields,has_key:true}),
    putKey:async () => { keys++; throw {detail:secret}; },
    verifyLLM:async () => { checks++; return {status:'available',detail:'ok'}; },
  }, result => { values=result; });
  await form.load();
  await form.save();
  assert.deepEqual([values.hasKey,keys,checks],[true,0,1]);
  form.editKey(secret);
  await form.save();
  assert.deepEqual([values.keyInput,values.hasKey,keys,checks],['',true,1,1]);
  assert.ok(values.error && !values.error.includes(secret));
});

for (const batch of [false,true]) {
  test((batch?'batch':'single')+' delete requires an open preview and explicit confirmation', async () => {
    for (const decision of ['cancel','close','confirm']) {
      const calls=[], removed=[];
      let state;
      const preview={cube_ids:['a','b'],preview_token:crypto.randomUUID()};
      const actions=createDatasetActions({
        deletePreview:async id => { assert.equal(id,'a'); return preview; },
        batchDeletePreview:async ids => { assert.deepEqual(ids,['a']); return preview; },
        delete:async (...args) => { calls.push(args); return {pending_directories:[]}; },
        batchDelete:async (...args) => { calls.push(args); return {...preview,pending_directories:[]}; },
      },{deleted:async ids=>removed.push(ids)},next=>{state=next;});
      const done=batch?actions.requestBatchDelete(['a']):actions.requestDelete({id:'a'});
      await Promise.resolve();
      assert.equal((batch?state.batchDialog:state.dialog).preview,preview);
      assert.deepEqual(calls,[]);
      if(decision==='close') actions.dispose();
      else actions.decide(decision==='confirm');
      actions.decide(true);
      await done;
      assert.deepEqual(calls,decision==='confirm'?[[batch?['a','b']:'a',preview.preview_token,true]]:[]);
      assert.deepEqual(removed,decision==='confirm'?[batch?['a','b']:['a']]:[]);
    }
  });
}
