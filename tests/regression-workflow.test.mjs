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
    assert.match(guide('regression'),/训练 · 修订 1 · 待确认.*继续编辑训练方案/s);
    assert.match(guide('classification'),/训练 · 修订 1 · 待确认.*继续编辑训练方案/s);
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
    // Train-only regression metrics without test set render train row cleanly without crashing.
    const trainOnlyHtml=render(RegressionScores,{metrics:{train:score}});
    assert.match(trainOnlyHtml,/<th>训练集拟合<\/th>/);
    assert.doesNotMatch(trainOnlyHtml,/测试|开发复现/);
    for(const [purpose,label] of [['independent_test','独立测试'],['development_regression','开发复现核验']]){
      assert.ok(render(RegressionScores,{metrics:{train:score,test:{...score,purpose}}}).includes(label));
    }
    const sameTable=render(RegressionScores,{metrics:{train:score,test:{...score,purpose:'independent_test'}},evaluationScope:'同表留出测试'});
    assert.match(sameTable,/<th>同表留出测试<\/th>/);
    assert.doesNotMatch(sameTable,/独立测试/);
    // ENVI sub-region inference viewer renders crop bounds and training-overlap audit.
    const {default:InferenceViewer}=await load('InferenceResultsView.tsx');
    const subRegionResult={
      model_id:'m1',run_id:'r1',kind:'envi',task_type:'classification',
      classes:{'0':'pe','1':'pet'},colors:{'0':'#111','1':'#222'},
      files:[{
        file_index:0,name:'huangqi_a.hdr',relative_path:'huangqi_a.hdr',
        total:288,classified:200,excluded:88,counts:{'0':180,'1':20},
        shape:[24,12],
        region:{mode:'split',row_start:0,row_end:24,col_start:12,col_end:24,shape:[24,12],full_shape:[24,24],training_overlap_pixels:0},
      }],
    };
    const viewerHtml=render(InferenceViewer,{sessionId:'s1',result:subRegionResult,fileIndex:0});
    assert.match(viewerHtml,/推理子区域：行 0–24，列 12–24（输出 24 × 12 ／ 原图 24 × 24）/);
    assert.match(viewerHtml,/与模型训练标注区无重叠/);
    const overlapResult={...subRegionResult,files:[{...subRegionResult.files[0],region:{...subRegionResult.files[0].region,training_overlap_pixels:16}}]};
    assert.match(render(InferenceViewer,{sessionId:'s1',result:overlapResult,fileIndex:0}),/注意：与模型训练标注区重叠 16 像元/);
    const unknown=structuredClone(subRegionResult);
    delete unknown.files[0].region.training_overlap_pixels;
    const unknownHtml=render(InferenceViewer,{sessionId:'s1',result:unknown,fileIndex:0});
    assert.match(unknownHtml,/重叠情况未核验/);
    assert.doesNotMatch(unknownHtml,/无重叠/);
    const regionNote='模型训练按区域均值 · 每标注区域 1 条光谱，本次 ENVI 染色按逐像元（1×1）独立预测（单像元噪声高于训练时的区域汇总谱）。';
    assert.match(render(InferenceSummary,{result:{...subRegionResult,evaluation_unit:'region',training_unit_note:regionNote}}),/逐像元（1×1）独立预测/);
  } finally {await server.close();}
});
