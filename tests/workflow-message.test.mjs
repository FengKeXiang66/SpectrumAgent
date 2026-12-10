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

test('review is one inline assistant message with the original validation and unsent-text gates',async()=>{
  const server=await createServer({server:{middlewareMode:true,watch:null,hmr:false},appType:'custom'});
  try{
    const {AssistantBarView}=await server.ssrLoadModule('/src/components/assistant/AssistantBar.tsx');
    const {default:useSession}=await server.ssrLoadModule('/src/components/assistant/useSession.ts');
    let base;
    function Probe(){base=useSession({enabled:true,generation:1});return null;}
    renderToStaticMarkup(createElement(Probe));
    const entries=[user('前面的需求'),reply('前面的回复'),user('草稿 model 修订 1：开始建模'),reply('已整理建模参数'),user('后面的消息'),reply('后面的回复')];
    const workflow={stage:'modeling',guide:{label:'建模'},busy:false,dirty:false,textDirty:false,uncertain:false,
      bindingMatches:true,tables:[{id:'table',name:'已预处理光谱'}],sources:[],inputFacts:null,modelRuns:[],
      modelMethods:{tasks:{classification:{pls:'PLS-DA'}}},nextStep:{title:'请核对当前参数',note:'尚未训练'},
      binding:{mode:'modeling',review:{operation_ref:'operation',input:{table_id:'table'},review_token:'token',
        draft:{draft_id:'model',revision:1,status:'ready',question:'配置已准备好',fields:[],issues:[],proposal:[],
          split_summary:{train_rows:8,test_rows:2,grouping:'source',independence:'conservative_source_not_physical_independence',sha256:'hash',excluded:[]}}}}};
    const render=(patch={},content='')=>renderToStaticMarkup(createElement(AssistantBarView,{
      session:{...base,projectId:'project',canSend:true,content,projects:[{id:'project',name:'测试'}],state:{...base.state,entries}},
      workflow:{...workflow,...patch},onHistory(){},onViewer(){}}));
    const html=render();
    const card=html.indexOf('data-event="workflow-review"');
    const transcript=html.indexOf('aria-label="对话记录"');
    assert.ok(card>transcript&&card>html.indexOf('已整理建模参数')&&card<html.indexOf('后面的消息'));
    assert.equal((html.match(/data-event="workflow-review"/g)??[]).length,1);
    assert.equal((html.match(/aria-label="当前 CSV 流程配置与结果"/g)??[]).length,1);
    assert.doesNotMatch(html,/class="spectral-tables"/);
    const train=/<button[^>]*>明确训练并保存模型与评价<\/button>/;
    assert.doesNotMatch(html.match(train)[0],/disabled/);
    assert.match(render({},'未发送的修改').match(train)[0],/disabled/);
    const failed=render({binding:{...workflow.binding,review:{...workflow.binding.review,input_error:{error:'CSV_MODEL_NONFINITE',detail:'这些模型要求有限特征'}}}});
    assert.match(failed,/CSV_MODEL_NONFINITE/);
    assert.match(failed.match(train)[0],/disabled/);
    const annotation=render({stage:'annotation',binding:null});
    assert.match(annotation,/data-event="workflow-review"/);
    assert.match(annotation,/标注已准备好，进入光谱提取/);
    assert.doesNotMatch(annotation,train);
  }finally{await server.close();}
});
