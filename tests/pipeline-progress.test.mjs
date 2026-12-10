import assert from 'node:assert/strict';
import test from 'node:test';
import {deriveStage} from '../src/components/assistant/workflow-guide.ts';
import {csvHandoffIssue,pipelineCardActionAllowed,readPipelineProgress,savePipelineProgress} from '../src/components/assistant/pipeline-progress.ts';
import {preprocessingPrompt,modelingPrompt} from '../src/components/assistant/workflow-prompts.ts';
import {extractionPrompt} from '../src/components/assistant/extraction-api.ts';

const image={cube_id:'image',annotation_version_id:null};
const saved={...image,annotation_version_id:'saved'};
const table={id:'csv',storage_kind:'csv_v3',history:[]};
const facts={phase:'ready',sources:[],tables:[],modelRuns:[]};
const at=(stage,extra={})=>({...facts,sources:[saved],tables:[table],progress:{version:1,stage,...(['csv','preprocessing','modeling','results'].includes(stage)?{tableId:'csv'}:{})},...extra});

test('fixed pipeline advances through CSV validation and preprocessing before modeling',()=>{
 const extraction={kind:'extraction',taskStatus:'succeeded',hasDataset:true};
 const processed={kind:'preprocessing',taskStatus:'succeeded',hasDataset:true};
 const result={kind:'modeling',taskStatus:'succeeded',hasModel:true};
 assert.equal(deriveStage(at('import',{sources:[image],tables:[]})),'annotation');
 assert.equal(deriveStage(at('annotation',{tables:[]})),'annotation');
 assert.equal(deriveStage(at('extraction',{tables:[]})),'extraction');
 assert.equal(deriveStage(at('extraction',{review:extraction})),'csv');
 assert.equal(deriveStage(at('csv',{review:extraction})),'csv');
 assert.equal(deriveStage(at('preprocessing',{review:extraction})),'preprocessing');
 assert.equal(deriveStage(at('preprocessing',{review:processed})),'modeling');
 assert.equal(deriveStage(at('modeling',{review:result})),'results');
});

test('old results, CSV history, external imports and cancelled drafts cannot change a locked step',()=>{
 const oldResults={modelRuns:[{id:'old',table_id:'csv'}]};
 assert.equal(deriveStage(at('extraction',oldResults)),'extraction');
 assert.equal(deriveStage(at('csv',oldResults)),'csv');
 assert.equal(deriveStage(at('preprocessing',oldResults)),'preprocessing');
 assert.equal(deriveStage(at('modeling',{review:{kind:'modeling',status:'cancelled'}})),'modeling');
 assert.equal(deriveStage(at('results',{sources:[]})),'results');
 assert.equal(deriveStage({...facts,tables:[{...table,history:[{op:'snv'}]}]}),'csv');
 assert.equal(deriveStage(at('modeling',{tables:[]})),'unknown');
 assert.equal(deriveStage(at('modeling',{review:{kind:'extraction',status:'ready'}})),'unknown');
});

test('navigation checkpoints survive refresh, reject rollback and stay scoped to project and conversation',()=>{
 const rows=new Map(),storage={getItem:key=>rows.get(key)??null,setItem:(key,value)=>rows.set(key,value)};
 const previous=savePipelineProgress(storage,'project','session',null,{version:1,stage:'preprocessing',tableId:'csv',csvTableId:'csv'});
 const model=savePipelineProgress(storage,'project','session',previous,{...previous,stage:'modeling',preprocessing:'unchanged'});
 assert.deepEqual(readPipelineProgress(storage,'project','session'),model);
 assert.equal(readPipelineProgress(storage,'other','session'),null);
 assert.equal(readPipelineProgress(storage,'project','other'),null);
 assert.throws(()=>savePipelineProgress(storage,'project','session',model,previous),/只能向下一步/);
 assert.throws(()=>readPipelineProgress({getItem:()=>'{"version":1,"stage":"bad"}'},'project','session'),/进度不可读/);
});

test('stage prompts are short and do not carry other stage configuration',()=>{
 const extraction=extractionPrompt('region_mean');
 const preprocessing=preprocessingPrompt(['SNV','L2 归一化']);
 const modeling=modelingPrompt({task:'分类建模',model:'PLS-DA',grouping:'按来源分组',training:'PCA，分量数 2'});
 for(const prompt of [extraction,preprocessing,modeling])assert.ok(prompt.length<150);
 assert.match(extraction,/已保存标注.*均值.*分类标签/);assert.doesNotMatch(extraction,/训练|预处理|模型/);
 assert.match(preprocessing,/SNV → L2 归一化/);assert.doesNotMatch(preprocessing,/标注|分类标签|训练|模型/);
 assert.match(modeling,/仅在训练集拟合.*先核对划分，不自动训练/);assert.doesNotMatch(modeling,/保存新 CSV|已保存标注/);
});

test('historical image cards cannot start alternate training or reopen earlier steps',()=>{
 for(const stage of ['import','annotation','extraction','csv','preprocessing','modeling','results']){
  for(const action of [{kind:'experiment_confirm'},{kind:'intake_start_training'},{kind:'study_auto_start'},{kind:'pairing_action',action:'train'}])assert.equal(pipelineCardActionAllowed(stage,action),false);
  assert.equal(pipelineCardActionAllowed(stage,{kind:'experiment_explain'}),true);
 }
 assert.equal(pipelineCardActionAllowed('annotation',{kind:'intake_enter_annotation'}),true);
 assert.equal(pipelineCardActionAllowed('modeling',{kind:'intake_enter_annotation'}),false);
});

test('CSV handoff catches a missing target before locking downstream input',()=>{
 assert.match(csvHandoffIssue(null),/读取/);
 assert.match(csvHandoffIssue({targets:{kind:'none'}}),/没有分类标签或回归目标/);
 for(const kind of ['classification','regression'])assert.equal(csvHandoffIssue({targets:{kind}}),'');
});
