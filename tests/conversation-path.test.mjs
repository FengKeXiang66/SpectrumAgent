import assert from 'node:assert/strict';
import test from 'node:test';
import {asksForNext,flowHint,stepCommand,trainingConsent} from '../src/components/assistant/conversation-path.ts';
import {editCommand} from '../src/components/assistant/chat-annotation.ts';
import {analysisCommand,previewDecision,adoptRequest} from '../src/components/assistant/analysis-guide.ts';
import {predictionDecision} from '../src/components/assistant/prediction-guide.ts';

const next=(stage,extra={})=>flowHint({project:'project',workflow:{stage},...extra});
test('a single read-only next step covers import to classification without scheduling a second split',()=>{
  assert.match(flowHint({}).note,/新建项目/);
  assert.match(next('empty').note,/路径/);
  assert.equal(stepCommand(next('data_intake',{brief:{imported:18,saved:0}}).prompt),'folders');
  assert.equal(stepCommand(next('data_intake',{annotation:{kind:'mapping'}}).prompt),'labels');
  assert.equal(stepCommand(next('data_intake',{brief:{imported:18,saved:0,mapping_record:true}}).prompt),'preview');
  assert.equal(stepCommand(next('data_intake',{annotation:{kind:'automatic',guide:'method',blocked:true}}).prompt),'screen');
  assert.equal(stepCommand(next('data_intake',{annotation:{kind:'automatic',operation:'start'}}).prompt),'annotate');
  assert.equal(editCommand(next('data_intake',{canvas:true}).prompt),'batch');
  assert.equal(next('data_intake',{brief:{imported:18,saved:18}}).prompt,'分块采样');
  assert.equal(stepCommand(next('sampling_review').prompt),'sample');
  assert.equal(stepCommand(next('data_intake',{sampled:true}).prompt),'split');
  assert.equal(next('training_draft_incomplete',{sampled:true,grouping:true}).prompt,'推荐划分');
  const modeling=next('training_draft_ready',{analysis:3});
  assert.equal(analysisCommand(modeling.prompt,{folds:3}),'models');
  assert.equal(previewDecision(next('study_preview',{hasPlan:true,search:true}).prompt,true,true),'study_confirm');
  assert.ok(adoptRequest(next('training_draft_incomplete',{canAdopt:true}).prompt));
  const ready=next('training_draft_ready',{adopted:true});
  assert.ok(trainingConsent(ready.prompt));
  assert.match(ready.note,/沿用原划分/);
  assert.equal(stepCommand(next('experiment_archived').prompt),'evaluate');
  assert.match(next('experiment_archived').note,/预测/);
  assert.equal(next('experiment_archived',{evaluated:true}).prompt,'预测新数据');
  assert.ok(!next('experiment_archived',{evaluated:true,picking:true}).prompt);
  assert.ok(predictionDecision(next('inference_draft_ready').prompt,{ready:true,editable:true,review_token:'live',revision:3},true));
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
test('questions, cancellations, and mixed edits cannot be treated as consent',()=>{
  for(const text of ['下一步','接下来怎么做？','查看流程进度','我做到哪了'])assert.ok(asksForNext(text));
  for(const text of ['下一步训练','下一步呢，再确认采样','先不要确认设置标签','确认采样吗？','确认开始自动标注，改成 2 像素','确认训练并预测']){
    assert.ok(!asksForNext(text)&&!stepCommand(text)&&!trainingConsent(text));
  }
  assert.equal(stepCommand('导出 A 数据分析报告'),'report-a');
  assert.equal(stepCommand('保存B训练模型报告'),'report-b');
  assert.equal(stepCommand('导出本次预测结果包'),'export');
});
