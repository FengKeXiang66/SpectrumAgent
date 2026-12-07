import assert from 'node:assert/strict';
import test from 'node:test';
import {createElement} from 'react';
import {renderToStaticMarkup} from 'react-dom/server';
import {createServer} from 'vite';

test('an empty workspace shows first-project creation and cannot create a chat or send work', async () => {
  const server = await createServer({server:{middlewareMode:true,watch:null,hmr:false},appType:'custom'});
  try {
    const {default:useSession} = await server.ssrLoadModule('/src/components/assistant/useSession.ts');
    const {default:S01} = await server.ssrLoadModule('/src/screens/S01.tsx');
    const {agent} = await server.ssrLoadModule('/src/components/assistant/api.ts');
    let session;
    function Probe() {session=useSession({enabled:true,generation:1});return null;}
    renderToStaticMarkup(createElement(Probe));
    const html = renderToStaticMarkup(createElement(S01,{session}));
    assert.match(html,/创建第一个项目/);
    assert.match(html,/项目名称/);
    assert.match(html,/保存位置（必选）/);
    assert.match(html,/请先新建项目/);
    assert.doesNotMatch(html,/默认项目|<textarea|选择目录导入数据/);
    assert.match(html,/<button type="button" aria-expanded="true">新建项目/);
    assert.match(html,/<button[^>]*disabled=""[^>]*>新建对话/);
    assert.equal(session.canSend,false);
    const calls=[];
    agent.createSession=async()=>{calls.push('create');throw Error('unexpected');};
    agent.sendMessage=async()=>{calls.push('send');throw Error('unexpected');};
    session.startNew();
    await session.request({content:'导入数据'});
    await assert.rejects(session.ensureSession(),/请先新建项目/);
    assert.deepEqual(calls,[]);
    const errorHtml = renderToStaticMarkup(createElement(S01,{session:{...session,projectError:'已有同名可用项目，请选择其他名称或切换到该项目'}}));
    assert.match(errorHtml,/<p class="agent-session-error" role="alert">已有同名可用项目/);
    assert.doesNotMatch(errorHtml,/重试加载/);
    agent.createProject=async()=>{throw Error('已有同名可用项目');};
    assert.equal(await session.createProject('首个项目','E:\\projects'),false);
    await assert.rejects(session.ensureSession(),/请先新建项目/);
    agent.createProject=async(name,output)=>{calls.push(['project',name,output]);return{id:'first',name};};
    agent.selectProject=async()=>({current_project_id:'first'});
    agent.listSessions=async()=>({sessions:[],next_cursor:null});
    assert.equal(await session.createProject('首个项目','E:\\projects'),true);
    assert.deepEqual(calls,[['project','首个项目','E:\\projects']]);
  } finally {await server.close();}
});
