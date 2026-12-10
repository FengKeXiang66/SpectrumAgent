import assert from 'node:assert/strict';
import test from 'node:test';
import {createElement} from 'react';
import {renderToStaticMarkup} from 'react-dom/server';
import {createServer} from 'vite';
import {modelingPreparation,searchDefaults} from '../src/components/assistant/csv-search.ts';
import {readPipelineProgress,savePipelineProgress} from '../src/components/assistant/pipeline-progress.ts';

const chains=[[],[{op:'snv',params:{}}]];
test('manual modeling, model search and preprocessing search keep their exact configuration versions',()=>{
 const fixed={task:'classification',model:'pls',n_components:2,seed:42,training_order:[]};
 assert.deepEqual(modelingPreparation(fixed),{configuration_version:2,parameters:fixed});
 const automatic=modelingPreparation({...fixed,...searchDefaults});
 assert.equal(automatic.configuration_version,3);
 assert.deepEqual(automatic.parameters.search_preprocessing,[[]]);
 assert.deepEqual(automatic.parameters.search_components,[1,2,3]);
 assert.equal(automatic.parameters.model,undefined);
 const preprocessing=modelingPreparation({...fixed,search_folds:4},chains);
 assert.equal(preprocessing.parameters.search_model_mode,'manual');
 assert.deepEqual(preprocessing.parameters.search_models,['pls']);
 assert.deepEqual(preprocessing.parameters.search_components,[2]);
 assert.deepEqual(preprocessing.parameters.search_preprocessing,chains);
 assert.equal(preprocessing.parameters.search_folds,4);
 assert.deepEqual(modelingPreparation({...fixed,...searchDefaults},chains).parameters.search_preprocessing,chains);
 const restored=modelingPreparation({...fixed,...searchDefaults,search_model_mode:'manual',model:'rf',n_estimators:7},chains);
 assert.deepEqual(restored.parameters.search_models,['rf']);
 assert.deepEqual(restored.parameters.search_trees,[7]);
});

test('candidate handoff survives refresh, stays conversation scoped and does not permit a fitted upstream chain',()=>{
 const entries=new Map(),storage={getItem:key=>entries.get(key)??null,setItem:(key,value)=>entries.set(key,value)};
 const selection={version:1,stage:'preprocessing',tableId:'csv',preprocessing:'search',preprocessingCandidates:chains};
 const p=savePipelineProgress(storage,'project','chat',null,selection);
 assert.deepEqual(readPipelineProgress(storage,'project','chat'),p);
 const next=savePipelineProgress(storage,'project','chat',p,{...p,stage:'modeling'});
 assert.deepEqual(readPipelineProgress(storage,'project','chat'),next);
 assert.equal(readPipelineProgress(storage,'project','other'),null);
 assert.throws(()=>savePipelineProgress(storage,'project','chat',next,p),/只能向下一步/);
 savePipelineProgress(storage,'project','bad',null,{...next,preprocessingCandidates:[[{op:'pca',params:{}}]]});
 assert.throws(()=>readPipelineProgress(storage,'project','bad'),/不可读/);
});

test('search templates remain stage specific while confirmation and results belong to conversation cards',async()=>{
 const server=await createServer({server:{middlewareMode:true,watch:null,hmr:false},appType:'custom'});
 try{
  const {WorkflowGuidePanelView}=await server.ssrLoadModule('/src/components/assistant/WorkflowGuidePanel.tsx');
  const {ExtractionPanelView}=await server.ssrLoadModule('/src/components/assistant/ExtractionPanel.tsx');
  const {default:CsvSearchResults}=await server.ssrLoadModule('/src/components/assistant/CsvSearchResults.tsx');
  const session={projectId:'project',enabled:true,canSend:true,content:'',state:{pending:null},currentEpoch:()=>1};
  const w={stage:'preprocessing',guide:{label:'预处理',note:'当前步骤',steps:[]},session,busy:false,binding:null,dirty:false,textDirty:false,uncertain:false,
   modelParameters:{...searchDefaults},steps:[],trainingSteps:[],tables:[{id:'csv',name:'CSV',storage_kind:'csv_v3'}],tableId:'csv',sources:[],
   inputFacts:{targets:{kind:'classification',missing_count:0},matrix:{shape:[20,5],precision:'float64'},axis:{axis_kind:'unknown'},
    rows:{sample_mapping_status:'unknown',sample_ids:[],source_ids:[],batch_ids:[]}},
   preprocessingSearch:true,preprocessingCandidates:chains,modelSearch:true,
   nextStep:{title:'当前步骤'},modelMethods:{tasks:{classification:{pls:'PLS-DA',svm:'SVM',rf:'RF'}},split_modes:[],grouping:[],
    search:{models:['pls','svm','rf'],preprocessing_presets:[{label:'原谱',steps:[]},{label:'SNV',steps:chains[1]}]}}};
  const sidebar=workflow=>renderToStaticMarkup(createElement(WorkflowGuidePanelView,{session,workflow,onFill(){}}));
  const preprocessing=sidebar(w);
  assert.match(preprocessing,/预处理方式/);assert.match(preprocessing,/自动寻优/);assert.match(preprocessing,/预处理寻优候选/);
  assert.doesNotMatch(preprocessing,/建模方式|明确寻优并训练|确认候选预处理链，进入建模/);
  const confirm=renderToStaticMarkup(createElement(ExtractionPanelView,{session,workflow:w}));
  assert.match(confirm,/<button[^>]*>确认候选预处理链，进入建模<\/button>/);
  const unsent=renderToStaticMarkup(createElement(ExtractionPanelView,{session:{...session,content:'未发送'},workflow:w}));
  assert.match(unsent,/<button[^>]*disabled=""[^>]*>确认候选预处理链，进入建模<\/button>/);
  const modeling=sidebar({...w,stage:'modeling',guide:{...w.guide,label:'建模'}});
  assert.match(modeling,/建模方式/);assert.match(modeling,/自动寻优范围/);
  assert.doesNotMatch(modeling,/预处理方式|明确寻优并训练/);
  const report={metric:'macro_f1',best:0,folds:[{},{}],candidates:[{id:0,score:0.8,preprocessing:[],model_parameters:{model:'pls',n_components:2},error:null,warnings:[]},
   {id:1,score:null,preprocessing:chains[1],model_parameters:{model:'pls',n_components:200},error:{error:'CSV_MODEL_COMPONENTS'},warnings:[]}]};
  const result=renderToStaticMarkup(createElement(CsvSearchResults,{report}));
  assert.match(result,/最佳候选 1/);assert.match(result,/CSV_MODEL_COMPONENTS/);assert.match(result,/测试集不参与选优/);
 }finally{await server.close();}
});
