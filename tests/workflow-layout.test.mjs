import assert from 'node:assert/strict';
import test from 'node:test';
import {createElement as h} from 'react';
import {renderToStaticMarkup} from 'react-dom/server';
import {createServer} from 'vite';

test('fixed stage templates stay in the sidebar; confirmations, tasks and results stay in conversation',async()=>{
  const server=await createServer({server:{middlewareMode:true,watch:null,hmr:false},appType:'custom'});
  try{
    const {AssistantBarView}=await server.ssrLoadModule('/src/components/assistant/AssistantBar.tsx');
    const {CsvWorkflowProvider}=await server.ssrLoadModule('/src/components/assistant/csv-workflow.tsx');
    const {default:useSession}=await server.ssrLoadModule('/src/components/assistant/useSession.ts');
    const {default:S01}=await server.ssrLoadModule('/src/screens/S01.tsx');
    const {WorkflowGuidePanelView}=await server.ssrLoadModule('/src/components/assistant/WorkflowGuidePanel.tsx');
    let base;
    function Probe(){base=useSession({enabled:true,generation:1});return null;}
    renderToStaticMarkup(h(Probe));
    const session={...base,projectId:'project',canSend:true,projects:[{id:'project',name:'测试'}]};
    const workflow={stage:'import',guide:{label:'导入',note:'准备数据',steps:[]},busy:false,dirty:false,textDirty:false,
      uncertain:false,bindingMatches:true,tables:[],sources:[],steps:[],inputFacts:null,modelRuns:[],
      nextStep:{title:'核对当前参数'}};
    const render=(sessionPatch={},workflowPatch={})=>{
      const value={...session,...sessionPatch};
      return renderToStaticMarkup(h(CsvWorkflowProvider,{session:value},h(AssistantBarView,{
        session:value,workflow:{...workflow,...workflowPatch},onHistory(){},onViewer(){}})));
    };
    const welcome=render();
    assert.match(welcome,/在「测试」中开始/);
    assert.match(welcome,/<button[^>]*>选择目录导入数据<\/button>/);
    assert.match(welcome,/<button[^>]*>发送<\/button>/);

    const review={operation_ref:'operation',input:{table_id:'table'},review_token:'token',draft_token:'draft-token',
      draft:{draft_id:'model',revision:1,status:'ready',question:'请核对建模参数',fields:[],issues:[],proposal:[]},
      input_error:{error:'CSV_MODEL_NONFINITE',detail:'这些模型要求有限特征'}};
    const model=render({}, {stage:'modeling',guide:{label:'建模'},binding:{mode:'modeling',review}});
    assert.match(model,/请核对建模参数/);
    assert.match(model,/CSV_MODEL_NONFINITE/);
    assert.match(model,/<button[^>]*disabled=""[^>]*>明确训练并保存模型与评价<\/button>/);

    const entries=[{event:'user',data:{content:'标注数据'}},
      {event:'done',data:{content:'请选择标注方式',annotation_target_cube_ids:[]}}];
    const annotation=render({state:{...base.state,entries}},
      {stage:'annotation',guide:{label:'保存标注'},sources:[{cube_id:'cube',annotation_version_id:'saved'}]});
    assert.match(annotation,/annotation-range-choice/);
    assert.match(annotation,/<button[^>]*>标注已准备好，进入光谱提取<\/button>/);
    const sidebar=renderToStaticMarkup(h(WorkflowGuidePanelView,{session,onFill(){},workflow:{...workflow,
      stage:'annotation',guide:{label:'保存标注',note:'保存后继续',steps:[]},sources:[{cube_id:'cube',display_name:'影像'}]}}));
    assert.match(sidebar,/标注 影像/);
    assert.doesNotMatch(sidebar,/标注已准备好，进入光谱提取|当前 CSV 流程配置与结果/);

    for(const pending of [{check_id:'check',tool:'datasets.import',reason:'确认接入',summary:{}},
      {plan_id:'plan',reason:'核对计划',steps:[]}]){
      const event='plan_id' in pending?'plan':'human_check';
      const timeline=[{event:'user',data:{content:'导入数据'}},{event,data:pending},
        {event:'user',data:{content:'后面的消息'}},{event:'done',data:{content:'后面的回复'}}];
      const html=render({state:{...base.state,entries:timeline,pending}});
      const position=html.indexOf('data-event="pending-action"');
      assert.ok(position>html.indexOf('aria-label="对话记录"')&&position<html.indexOf('后面的消息'));
      assert.equal((html.match(/data-event="pending-action"/g)??[]).length,1);
      assert.match(html,/<button[^>]*>批准<\/button>/);
      assert.match(html,/<button[^>]*>拒绝<\/button>/);
    }
    const recovery=render({active:{id:'chat',project_id:'project',request:{status:'interrupted'}},
      state:{...base.state,error:'连接中断'}});
    assert.match(recovery,/<button[^>]*>核对并继续未完成<\/button>/);
    assert.match(render({state:{...base.state,busy:true}}),/<button[^>]*>停止<\/button>/);
    const results=render({}, {stage:'results',guide:{label:'结果'},modelRuns:[{id:'model'}]});
    assert.ok(results.indexOf('aria-label="CSV 模型评价与产物"')>results.indexOf('data-event="workflow-review"'));

    const page=renderToStaticMarkup(h(S01,{session}));
    const split=page.indexOf('<aside class="assistant-s01-right"');
    const middle=page.slice(page.indexOf('<div class="assistant-s01-mid"'),split);
    const right=page.slice(split);
    assert.match(middle,/工作区视图/);
    assert.match(middle,/选择目录导入数据/);
    assert.match(right,/aria-label="分析流程"/);
    assert.doesNotMatch(right,/发送与会话操作|当前对话操作|spectral-tables|工作区视图|明确训练并保存模型与评价/);
  }finally{await server.close();}
});
