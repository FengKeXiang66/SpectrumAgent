import assert from 'node:assert/strict';
import test from 'node:test';
import {createElement} from 'react';
import {renderToStaticMarkup} from 'react-dom/server';
import {createServer} from 'vite';
import {currentWorkflowGuide,pipelineLabels} from '../src/components/assistant/workflow-guide.ts';

const empty={phase:'ready',sources:[],tables:[],modelRuns:[]};
const image={cube_id:'image',display_name:'影像',annotation_version_id:null};
const saved={...image,annotation_version_id:'saved'};
const table={id:'csv',name:'光谱',storage_kind:'csv_v3',history:[],n_samples:20,n_bands:5};
const csv={...empty,tables:[table],selectedTableId:'csv'};

test('one seven-step pipeline covers images, annotations, external CSVs and model results',()=>{
 const cases=[
  [empty,'import'],[{...empty,sources:[image]},'annotation'],[{...empty,sources:[saved]},'extraction'],
  [csv,'csv'],[{...csv,progress:{version:1,stage:'preprocessing',tableId:'csv'}},'preprocessing'],[{...csv,progress:{version:1,stage:'modeling',tableId:'csv'}},'modeling'],
  [{...csv,tables:[{...table,history:[{op:'snv'}]}]},'csv'],
  [{...csv,modelRuns:[{id:'model',table_id:'csv'}]},'results'],
  [{...empty,tables:[{...table,storage_kind:'legacy_readonly'}]},'csv'],
 ];
 for(const [facts,expected] of cases){
  const guide=currentWorkflowGuide(facts);
  assert.equal(guide.stage,expected);
  assert.deepEqual(guide.steps.map(s=>s.label),['导入','保存标注','光谱提取','CSV','预处理','建模','结果']);
  assert.deepEqual(guide.steps.map(s=>s.label),pipelineLabels);
  assert.equal(guide.steps.filter(s=>s.status==='current').length,1);
 }
 assert.deepEqual(currentWorkflowGuide(csv).steps.slice(1,3).map(s=>s.status),['skipped','skipped']);
});

test('current drafts and unsettled tasks outrank later data and historical results',()=>{
 const facts={...csv,sources:[saved],modelRuns:[{id:'old',table_id:'csv'}]};
 for(const [kind,stage] of [['extraction','extraction'],['preprocessing','preprocessing'],['modeling','modeling']]){
  for(const taskStatus of [undefined,'running','needs_reconciliation','failed']){
   assert.equal(currentWorkflowGuide({...facts,review:{kind,status:'pending_review',taskStatus}}).stage,stage);
  }
 }
 assert.equal(currentWorkflowGuide({...facts,review:{kind:'modeling',taskStatus:'succeeded',hasModel:true}}).stage,'results');
 assert.equal(currentWorkflowGuide({...csv,review:{kind:'extraction',taskStatus:'succeeded',hasDataset:true}}).stage,'csv');
 assert.equal(currentWorkflowGuide({...csv,review:{kind:'preprocessing',taskStatus:'succeeded',hasDataset:true}}).stage,'modeling');
 assert.equal(currentWorkflowGuide({...csv,review:{kind:'extraction',taskStatus:'succeeded',hasDataset:false}}).stage,'csv');
 assert.equal(currentWorkflowGuide({...csv,modelRuns:[{id:'old',table_id:'csv'}],progress:{version:1,stage:'modeling',tableId:'csv'}}).stage,'modeling');
});

test('unreadable state stays unknown and does not claim completed steps',()=>{
 for(const phase of ['loading','error']){
  const guide=currentWorkflowGuide({...csv,phase,review:{kind:'modeling',status:'ready'}});
  assert.equal(guide.stage,'unknown');
  assert.equal(guide.steps.length,7);
  assert.ok(guide.steps.every(s=>s.status==='upcoming'));
 }
});

test('sidebar renders only stage operators; review gates use binding rather than display stage',async()=>{
 const server=await createServer({server:{middlewareMode:true,watch:null,hmr:false},appType:'custom'});
 try{
  const {WorkflowGuidePanelView}=await server.ssrLoadModule('/src/components/assistant/WorkflowGuidePanel.tsx');
  const {ExtractionPanelView}=await server.ssrLoadModule('/src/components/assistant/ExtractionPanel.tsx');
  const session={projectId:'project',activeSessionId:'session',canSend:true,enabled:true,state:{entries:[],pending:null},
   content:'',selectionEpoch:1,workspace:{},records:[],currentEpoch:()=>1,openAnnotation(){}};
  const make=(facts,extra={})=>({session,guide:currentWorkflowGuide(facts),stage:currentWorkflowGuide(facts).stage,
   sources:facts.sources,tables:facts.tables,tableId:facts.selectedTableId??'',selected:[],steps:[],trainingSteps:[],
   modelParameters:{task:'classification',model:'pls'},modelMethods:{tasks:{classification:{pls:'PLS-DA'}},split_modes:[],grouping:[],limitations:[]},
   binding:null,bindingMatches:false,busy:false,dirty:false,inputDirty:false,textDirty:false,uncertain:false,inputFacts:null,modelRuns:facts.modelRuns,
   nextStep:{title:'下一步',note:'按当前数据继续'},...extra});
  const regions=['导入数据','保存区域标注','提取输入与算子','CSV 产物核对','CSV 输入与有序预处理','CSV 建模输入与配置','模型结果操作'];
  const cases=[[empty,regions[0]],[{...empty,sources:[image]},regions[1]],[{...empty,sources:[saved]},regions[2]],
   [csv,regions[3]],[{...csv,progress:{version:1,stage:'preprocessing',tableId:'csv'}},regions[4]],[{...csv,progress:{version:1,stage:'modeling',tableId:'csv'}},regions[5]],
   [{...csv,modelRuns:[{id:'model',table_id:'csv'}]},regions[6]]];
  for(const [facts,expected] of cases){
   const html=renderToStaticMarkup(createElement(WorkflowGuidePanelView,{session,workflow:make(facts),onFill(){}}));
   assert.doesNotMatch(html,/主输入框用途|aria-label="当前工作阶段"/);
   assert.equal((html.match(/aria-label="分析流程"/g)??[]).length,1);
   const progress=html.match(/<ol class="guide-progress"[^>]*>(.*?)<\/ol>/s)[1];
   assert.equal((progress.match(/<li /g)??[]).length,7);
   for(const region of regions)assert.equal(html.includes(`aria-label="${region}"`),region===expected,expected+': '+region);
   assert.doesNotMatch(html,/直接使用该 CSV 建模|使用当前 CSV 建立新模型|固定输入影像|意图用途/);
   if(expected==='提取输入与算子'){
    assert.match(html,/全选已保存标注的影像/);
    assert.doesNotMatch(html,/1–8|最多.*8|数量上限/);
   }
  }
  const draft={draft_id:'draft',revision:3,status:'ready',question:'已核对',fields:[],issues:[],proposal:[],
   split_summary:{train_rows:16,test_rows:4,grouping:'source',independence:'conservative_source_not_physical_independence',sha256:'hash',excluded:[]}};
  const binding={mode:'modeling',review:{operation_ref:'original',input:{table_id:'csv'},draft_token:'draft-token',review_token:'review-token',draft}};
  const render=(options={},text='')=>renderToStaticMarkup(createElement(ExtractionPanelView,{session:{...session,content:text},workflow:make({...csv,progress:{version:1,stage:'modeling',tableId:'csv'}},{binding,bindingMatches:true,...options})}));
  const button=(html,label)=>html.match(new RegExp('<button[^>]*>'+label+'</button>'))?.[0];
  const train='明确训练并保存模型与评价',accept='接受以上回答与建议',review='重新核验当前配置';
  // Another stage cannot execute this draft; the server binding is retained.
  assert.equal(button(render({stage:'extraction'}),train),undefined);
  assert.doesNotMatch(button(render(),train),/disabled/);
  assert.match(button(render({},'未发送的修改'),train),/disabled/);
  assert.match(button(render({bindingMatches:false}),train),/disabled/);
  assert.match(button(render({bindingMatches:false}),review),/disabled/);
  const pending={...binding,review:{...binding.review,review_token:null,draft:{...draft,status:'pending_review',proposal:[{field:'seed',label:'随机种子',action:'set',value:42}]}}};
  assert.doesNotMatch(button(render({binding:pending}),accept),/disabled/);
  assert.match(button(render({binding:pending}),train),/disabled/);
  assert.match(button(render({binding:pending},'未发送'),accept),/disabled/);
 }finally{await server.close();}
});
