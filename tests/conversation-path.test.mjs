import assert from 'node:assert/strict';
import test from 'node:test';
import {flowHint,stepTargets} from '../src/components/assistant/conversation-path.ts';
const stepCommand=prompt=>stepTargets[prompt];
const next=(stage,extra={})=>flowHint({project:'project',workflow:{stage},...extra});
test('a single read-only next step covers import to classification without scheduling a second split',()=>{
  assert.match(flowHint({}).note,/新建项目/);
  assert.match(next('empty').note,/路径/);
  assert.equal(stepCommand(next('data_intake',{brief:{imported:18,saved:0}}).prompt),'folders');
  assert.equal(stepCommand(next('data_intake',{annotation:{kind:'mapping'}}).prompt),'labels');
  assert.equal(stepCommand(next('data_intake',{brief:{imported:18,saved:0,mapping_record:true}}).prompt),'preview');
  assert.equal(stepCommand(next('data_intake',{annotation:{kind:'automatic',guide:'method',blocked:true}}).prompt),'screen');
  assert.equal(stepCommand(next('data_intake',{annotation:{kind:'automatic',operation:'start'}}).prompt),'annotate');
  assert.equal(stepCommand(next('data_intake',{canvas:true}).prompt),'batch');
  assert.equal(next('data_intake',{brief:{imported:18,saved:18}}).prompt,'分块采样');
  assert.equal(stepCommand(next('sampling_review').prompt),'sample');
  assert.equal(stepCommand(next('data_intake',{sampled:true}).prompt),'split');
  assert.equal(next('training_draft_incomplete',{sampled:true,grouping:true}).prompt,'确认划分');
  const modeling=next('training_draft_ready',{analysis:3});
  assert.equal(stepCommand(modeling.prompt),'models');
  assert.equal(stepCommand(next('study_preview',{hasPlan:true,search:true}).prompt),'search');
  assert.equal(stepCommand(next('training_draft_incomplete',{canAdopt:true}).prompt),'adopt');
  const ready=next('training_draft_ready',{adopted:true});
  assert.equal(stepCommand(ready.prompt),'train');
  assert.match(ready.note,/沿用原划分/);
  assert.equal(stepCommand(next('experiment_archived').prompt),'evaluate');
  assert.match(next('experiment_archived').note,/预测/);
  assert.equal(next('experiment_archived',{evaluated:true}).prompt,'预测新数据');
  assert.ok(!next('experiment_archived',{evaluated:true,picking:true}).prompt);
  assert.equal(stepCommand(next('inference_draft_ready').prompt),'predict');
  assert.match(next('inference_completed').note,/B 报告/);
});
test('running, unresolved and blocked states do not claim readiness',()=>{
  for (const stage of ['sampling_running','study_running','training_running','inference_running']) {
    assert.doesNotMatch(next(stage,{sampled:true}).prompt??'',/确认|划分|采用/);
  }
  assert.ok(!next('sampling_review',{sampleMissing:true}).prompt);
  assert.ok(!next('training_draft_ready',{analysis:0}).prompt);
  assert.ok(!next('data_intake',{annotation:{kind:'automatic',operation:'start',blocked:true}}).prompt);
  assert.ok(!next('data_intake',{annotation:{kind:'automatic',guide:'scope',blocked:true,issues:['已保存']}}).prompt);
  assert.ok(!next('training_draft_ready',{editing:true,adopted:true}).prompt);
  assert.match(next('experiment_archived',{picking:true}).note,/光谱表/);
});
test('only the next-step panel targets existing actions, never parses sentences',()=>{
  assert.equal(stepTargets['确认划分'],'groups');
  assert.equal(stepTargets['确认预测'],'predict');
  assert.equal(stepTargets['不要确认预测'],undefined);
  assert.equal(stepTargets['下一步？'],undefined);
  assert.equal(stepTargets[next('inference_completed').prompt],'export');
});
