import assert from 'node:assert/strict';
import test from 'node:test';
import {readFileSync} from 'node:fs';
import {createElement} from 'react';
import {renderToStaticMarkup} from 'react-dom/server';
import {createServer} from 'vite';

test('continuous targets, regression metrics, RMSE order and workflow operators',async()=>{
  const server=await createServer({server:{middlewareMode:true,watch:null,hmr:false},appType:'custom'});
  const load=file=>server.ssrLoadModule('/src/components/assistant/'+file);
  const render=(component,props)=>renderToStaticMarkup(createElement(component,props));
  try {
    const {CsvReviewOptions}=await load('CsvImportCard.tsx');
    const card={stage:'review',layout_kind:'wide_spectral',source_ref:'S1',expected_sha256:'a'.repeat(64),target_col_ref:'C2'};
    assert.match(render(CsvReviewOptions,{card,choices:{target_kind:'regression'},canAct:true}),/任务类型.*分类.*checked.*回归/);
    assert.doesNotMatch(render(CsvReviewOptions,{card:{...card,unlabeled_confirmed:true},choices:{}}),/任务类型/);
    const {RegressionScores}=await load('ExperimentResults.tsx');
    const score={r2:.8,rmse:2,mae:1,rpd:null,bias:0,n:20};
    assert.match(render(RegressionScores,{metrics:{train:score,test:score}}),/R² ↑.*RMSE ↓.*MAE ↓.*RPD ↑.*Bias（越近 0 越好）.*0.8000/);
    const source=file=>readFileSync(new URL('../src/components/assistant/'+file,import.meta.url),'utf8');
    assert.match(source('ExperimentResults.tsx'),/regression_scatter.*regression_residuals.*train_input.*test_input/);
    const {default:Guide}=await load('WorkflowGuidePanel.tsx');
    const guide=task_type=>render(Guide,{session:{projectId:'p',records:[],state:{entries:[]},content:'',
      active:{workflow_state:{stage:'training_draft_ready',training_draft:{active:true,revision:1,
        run_status:'idle',ready:true,task_type}}}},onFill(){}});
    assert.match(guide('regression'),/>PLSR<.*>SVR<.*>随机森林回归</s);
    assert.match(guide('classification'),/>PLS-DA</);
    const {RegressionRanking}=await load('StudyLeaderboard.tsx');
    const html=render(RegressionRanking,{result:{candidates:[{id:2,cv_rmse:3},{id:1,cv_rmse:1}],recommended:1}});
    assert.match(html,/CV RMSE ↓.*R² ↑.*MAE ↓.*RPD ↑/);
    assert.match(html,/1.0000.*采用推荐.*3.0000/);
    const {regressionGroups,operatorGroups}=await load('workflow-guide.ts');
    const labels=groups=>groups.flatMap(g=>g.actions.map(a=>a.label));
    assert.ok(labels(operatorGroups).includes('PLS-DA'));
    for(const name of ['PLSR','SVR','随机森林回归'])assert.ok(labels(regressionGroups).includes(name));
    const {InferenceSummary}=await load('InferenceResultsView.tsx');
    assert.match(render(InferenceSummary,{result:{task_type:'regression',distribution:{n:1,min:1,p5:1,median:1,p95:1,max:1,mean:1,std:0}}}),/连续预测分布/);
  } finally {await server.close();}
});
