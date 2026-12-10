import assert from 'node:assert/strict';
import test from 'node:test';
import {independentRowsReason,restoredWorkflowBinding,workflowNextStep} from '../src/components/assistant/csv-workflow-state.ts';

const base={mode:'modeling',dirty:false,inputDirty:false,textDirty:false,hasText:false,uncertain:false,
 binding:{mode:'modeling',review:{draft:{status:'needs_input',fields:[],proposal:[]}}}};

test('restoration preserves an unfinished operation ahead of older downstream results',()=>{
 const result={mode:'modeling',review:{operation_ref:'old-model',task:{status:'succeeded'}}};
 const preprocessing={mode:'csv',review:{operation_ref:'original',draft_token:'draft-token',review_token:'review-token',draft:{status:'ready'}}};
 assert.equal(restoredWorkflowBinding([result,preprocessing]),preprocessing);
 const extraction={mode:'extraction',review:{operation_ref:'running-extraction',task:{status:'running'}}};
 assert.equal(restoredWorkflowBinding([result,{...preprocessing,review:{task:{status:'succeeded'}}},extraction]),extraction);
 assert.equal(restoredWorkflowBinding([result,{mode:'csv',review:{draft:{status:'cancelled'}}}]),result);
 assert.equal(restoredWorkflowBinding([{mode:'modeling',review:null}]),null);
});

test('an unfinished model stays recoverable when the sidebar browses extraction',()=>{
 const next=workflowNextStep({...base,mode:'extraction',dirty:true,textDirty:true});
 assert.equal(next.resume,true);assert.match(next.title,/CSV 建模/);assert.match(next.note,/返回继续/);
 assert.match(workflowNextStep({...base,dirty:true,hasText:true}).note,/无需取消重建/);
 assert.equal(workflowNextStep({...base,inputDirty:true}).resume,true);
});

test('next action follows pending, cleared input, verified split, and original task state',()=>{
 const pending={...base,binding:{mode:'modeling',review:{draft:{fields:[],proposal:[{field:'seed',value:42}]}}}};
 assert.match(workflowNextStep(pending).title,/接受本轮/);
 assert.match(workflowNextStep({...pending,groupingReason:'含影像来源'}).title,/分组方式/);
 assert.match(workflowNextStep({...pending,hasText:true}).title,/发送/);
 assert.match(workflowNextStep({...pending,textDirty:true}).title,/重新核验/);
 assert.match(workflowNextStep({...base,binding:{mode:'modeling',review:{draft:{fields:[],proposal:[],status:'ready'},review_token:'verified'}}}).title,/开始训练/);
 assert.match(workflowNextStep({...base,uncertain:true}).title,/原任务/);
 assert.match(workflowNextStep({...base,binding:{mode:'modeling',review:{task:{status:'succeeded'}}}}).title,/已完成/);
});

test('image and repeated-sample CSVs cannot be offered as independent rows',()=>{
 const rows={sample_ids:[null,null]};
 assert.match(independentRowsReason(null),/读取/);
 for(const facts of [{sources:[{}]},{extraction:{method:'mean'}},{spatial:{source_shapes:{image:[10,10]}}},{spatial:{rows:[1,null]}}])
  assert.match(independentRowsReason({rows,...facts}),/不能使用逐行/);
 assert.match(independentRowsReason({rows:{sample_ids:['same','same']}}),/重复实物/);
 assert.equal(independentRowsReason({rows:{sample_ids:['a','b']},sources:[],extraction:null,spatial:{source_shapes:{},rows:[null,null]}}),'');
});
