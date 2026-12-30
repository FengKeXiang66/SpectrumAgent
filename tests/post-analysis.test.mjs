import assert from 'node:assert/strict';
import test from 'node:test';
import {createElement} from 'react';
import {renderToStaticMarkup} from 'react-dom/server';
import {createServer} from 'vite';
import {analysisCommand,analysisGuide,reportPreview} from '../src/components/assistant/analysis-guide.ts';
import {actionLabel} from '../src/components/assistant/ui-actions.ts';

const step=(s,tool='experiments.data_profile_presentation')=>({event:'step',data:{tool,status:'ok',result_summary:s}});
const meta={analysis_revision:4,analysis_variant:'SNV',analysis_folds:3,profile_id:'current'};
const draft=step({draft_revision:4},'experiments.draft_presentation');
const split=[step(meta),draft,{event:'clarify'}];

test('one guide moves after interpretation and expires with its training revision',()=>{
  const next=analysisGuide(split,1,4);
  assert.equal(next.replyIndex,2);
  assert.equal(next.folds,3);
  assert.equal(analysisGuide(split,1,5),undefined);
  assert.equal(analysisGuide(split,-1,4),undefined);
  const advice=[...split,{event:'user'},step({analysis_revision:4,profile_id:'current',advice_only:true}),{event:'done'}];
  assert.equal(analysisGuide(advice,1,4).replyIndex,5);
  assert.equal(analysisGuide(advice,1,4).hasAdviceReply,true);
  const update=[...advice,{event:'user'},step({...meta,profile_id:'other',analysis_folds:0}),{event:'done'}];
  const active=analysisGuide(update,1,4);
  assert.equal(active.folds,0);
  assert.equal(active.hasAdviceReply,false);
  assert.equal(active.profileId,'other');
  assert.equal(analysisGuide([...split,{event:'user'},step(meta),{event:'error'}],1,4),undefined);
});

test('narrow conversational shortcuts never confirm a run or silently replace another pipeline',()=>{
  const next=analysisGuide(split,1,4);
  for(const t of ['比较原谱和 SNV','预览对比方案','帮我对比原始光谱与snv。'])assert.equal(analysisCommand(t,next),'compare');
  for(const t of ['不要比较原谱和SNV','帮我比较原谱和SNV并训练','确认训练','为什么对比原谱和SNV？','下一步直接训练'])assert.equal(analysisCommand(t,next),undefined);
  assert.equal(analysisCommand('比较原谱和SNV',{...next,variant:'当前预处理'}),undefined);
  assert.equal(analysisCommand('请 AI 解读 A 报告',next),'advice');
  assert.equal(analysisCommand('下一步？',next),'guide');
  assert.equal(analysisCommand('调整预处理',next),'edit');
  assert.equal(analysisCommand('核对训练方案',next),'review');
  assert.equal(actionLabel({kind:'study_profile_preview'}),'预览 A 报告建议的对比方案');
});

test('preview and ranking explain the metric, keep details and require separate adoption',async()=>{
  const vite=await createServer({server:{middlewareMode:true,watch:null,hmr:false},appType:'custom'});
  try{
    const {default:Preview}=await vite.ssrLoadModule('/src/components/assistant/StudyPreview.tsx');
    const {ReportComparison}=await vite.ssrLoadModule('/src/components/assistant/StudyCard.tsx');
    const grid={prepCount:2,modelCount:3,models:[],preparations:[],scoring:'观测级折均值',grouping:'按项目 CSV 来源分组',folds:3,seed:42,notice:'本次仅训练集'};
    const study={...meta,analysis_profile_id:'current',study_grid_json:JSON.stringify(grid)};
    assert.equal(reportPreview({...study,analysis_profile_id:undefined}),false);
    const show=study=>renderToStaticMarkup(createElement(Preview,{study,original:'full'}));
    assert.match(show(study),/PLS-DA.*按来源分组.*3 折验证.*6 个候选.*宏平均 F1.*另行确认/);
    assert.match(show({...study,task_type:'regression'}),/PLS 回归.*RMSE/);
    const result={folds:3,best:2,candidates:[
      {id:1,model_kind:'plsda',preprocessing:[{op:'snv'}],cv_accuracy:.61,cv_f1:.43,n_components:1},
      {id:2,model_kind:'plsda',preprocessing:[],cv_accuracy:.54,cv_f1:.47,n_components:2},
      {id:3,model_kind:'plsda',preprocessing:[],cv_accuracy:.70,cv_f1:.42,n_components:3}]};
    const render=result=>renderToStaticMarkup(createElement(ReportComparison,{variant:'SNV',result,enabled:false}));
    const html=render(result);
    assert.match(html,/建议先试原谱.*准确率更高.*0.470.*54.00%.*0.430.*61.00%.*disabled.*采用并核对训练方案/s);
    assert.doesNotMatch(html,/70.00%|开始训练/);
    assert.doesNotMatch(render({...result,candidates:result.candidates.slice(1)}),/建议先试|采用并核对/);
  }finally{await vite.close();}
});
