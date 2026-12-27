import assert from 'node:assert/strict';
import test from 'node:test';
import {createElement} from 'react';
import {renderToStaticMarkup} from 'react-dom/server';
import {createServer} from 'vite';
import {workflowMessageAnchor} from '../src/components/assistant/workflow-message.ts';

const user=content=>({event:'user',data:{content}});
const reply=content=>({event:'done',data:{content}});

test('configuration stays beside its own reply when later messages or older history arrive',()=>{
  const entries=[user('草稿 model 修订 1：开始建模'),reply('已整理建模参数'),user('解释一下光谱'),reply('这是其他回复')];
  assert.equal(workflowMessageAnchor(entries,'model'),1);
  assert.equal(workflowMessageAnchor([user('更早记录'),reply('旧回复'),...entries],'model'),3);
  const updated=[...entries,user('草稿 model 修订 2：改为按来源分组'),reply('分组已更新')];
  assert.equal(workflowMessageAnchor(updated,'model'),5);
  assert.equal(workflowMessageAnchor([...updated,user('新问题')],'model'),5);
  assert.equal(workflowMessageAnchor([],undefined),-1);
  assert.equal(workflowMessageAnchor(entries,'other'),3);
});

test('only the latest published edit review has a confirmation button', async()=>{
  const server=await createServer({server:{middlewareMode:true,watch:null,hmr:false},appType:'custom'});
  try {
    const {default:AssistantBar}=await server.ssrLoadModule('/src/components/assistant/AssistantBar.tsx');
    const {default:useSession}=await server.ssrLoadModule('/src/components/assistant/useSession.ts');
    let base;
    function Probe(){base=useSession({enabled:true,generation:1});return null;}
    renderToStaticMarkup(createElement(Probe));
    const render=entries=>renderToStaticMarkup(createElement(AssistantBar,{
      session:{...base,projectId:'project',canSend:true,content:'',projects:[{id:'project',name:'测试'}],
        state:{...base.state,entries}},onHistory(){},onViewer(){}}));
    const offer={offer_id:'11111111-1111-4111-8111-111111111111',revision:2,expires:Date.now()/1000+600,label:'关闭训练草稿'};
    const question={event:'clarify',data:{question:'拟关闭当前未提交的训练草稿。'}};
    const entries=[user('关闭方案'),{event:'step',data:{seq:1,tool:'experiment.edit_review',status:'ok',result_summary:offer}},question];
    assert.match(render(entries),/<button[^>]*>确认关闭训练草稿<\/button>/);
    assert.doesNotMatch(render([user('解释一下'),question]),/确认关闭训练草稿/);
    assert.doesNotMatch(render([...entries,user('稍后再说'),reply('好的')]),/确认关闭训练草稿/);
    offer.expires=1;
    assert.match(render(entries),/<button[^>]*disabled[^>]*>确认关闭训练草稿<\/button>/);
    const pair={pairing_preview_id:offer.offer_id,paired_training_available:true};
    const preview=[user('配对'),{event:'step',data:{seq:2,tool:'experiments.pairing_preview',status:'ok',result_summary:pair}},question];
    assert.match(render(preview),/用配对结果建立训练草稿/);
    assert.match(render([...preview.slice(0,-1),reply('已配对')]),/用配对结果建立训练草稿/);
    assert.doesNotMatch(render([...preview,user('稍后再说'),reply('好的')]),/用配对结果建立训练草稿/);
    pair.paired_training_available=false;
    assert.doesNotMatch(render(preview),/用配对结果建立训练草稿/);
  } finally { await server.close(); }
});

test('old CSV receipts remain readable in the unified chat without resurrecting the approval UI',async()=>{
  const server=await createServer({server:{middlewareMode:true,watch:null,hmr:false},appType:'custom'});
  try{
    const {default:AssistantBar}=await server.ssrLoadModule('/src/components/assistant/AssistantBar.tsx');
    const {default:useSession}=await server.ssrLoadModule('/src/components/assistant/useSession.ts');
    let base;
    function Probe(){base=useSession({enabled:true,generation:1});return null;}
    renderToStaticMarkup(createElement(Probe));
    const entries=[user('旧的建模要求'),reply('已整理建模参数'),user('后面的消息'),reply('后面的回复')];
    const html=renderToStaticMarkup(createElement(AssistantBar,{
      session:{...base,projectId:'project',canSend:true,content:'',projects:[{id:'project',name:'测试'}],state:{...base.state,entries}},
      onHistory(){},onViewer(){}}));
    assert.match(html,/旧的建模要求.*已整理建模参数.*后面的消息/s);
    assert.doesNotMatch(html,/workflow-review|明确训练并保存模型与评价|当前 CSV 流程配置与结果/);
  }finally{await server.close();}
});
