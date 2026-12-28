import assert from 'node:assert/strict';
import test from 'node:test';
import { accuracyGap, candidateCommand, candidatePage, compatibleCandidates, filterCandidates, hasPrecisionRecall, sortCandidates, topCandidates } from '../src/components/assistant/study-ranking.ts';

test('accuracy differences use percentage points only for comparable observation scores',()=>{
  const row={train_accuracy:.9869,cv_accuracy:.8043};
  assert.deepEqual(accuracyGap(row),{text:'+18.26',highlight:true});
  assert.deepEqual(accuracyGap({train_accuracy:.8,cv_accuracy:.7}),{text:'+10.00',highlight:true});
  assert.deepEqual(accuracyGap({train_accuracy:.7,cv_accuracy:.8}),{text:'-10.00',highlight:false});
  assert.equal(accuracyGap({cv_accuracy:.8}),null);
  assert.equal(accuracyGap({...row,evaluation_target:'sample'}),null);
  assert.equal(accuracyGap({...row,error:'无效'}),null);
});

const rows = Array.from({length:225},(_,index)=>({id:index+1,name:index%2?'SG1 / L2':'SG2 / SNV',
  n_components:2+index%15,cv_f1:index===224?undefined:1-index/1000,preprocessing:[]}));

test('three ranking metrics reorder the compact top ten without changing the saved order',()=>{
  const candidates=rows.slice(0,12).map(row=>({...row,cv_precision:.6,cv_recall:.6}));
  candidates[10].cv_precision=.95;
  candidates[11].cv_recall=.96;
  const failed={...candidates[0],id:90,error:'invalid',cv_precision:1,cv_recall:1,cv_f1:1};
  const input=[failed,...candidates];
  for(const [key,winner] of [['balanced',1],['precision',11],['recall',12]]){
    const sorted=sortCandidates(input,key);
    assert.equal(sorted.at(-1),failed);
    assert.equal(topCandidates(sorted).length,10);
    assert.equal(topCandidates(sorted)[0].id,winner);
    assert.equal(input[0],failed);
  }
  assert.ok(hasPrecisionRecall(input));
  assert.ok(!hasPrecisionRecall([failed,...rows]));
});

test('ties use F1, fewer components, fewer steps and smaller ID; missing metrics sort last',()=>{
  const base={cv_precision:.7,cv_f1:.6,n_components:2,preprocessing:[]};
  const input=[{id:1,cv_precision:undefined},{id:2,cv_f1:.8},{id:3,n_components:1},
    {id:4,preprocessing:[{op:'center'}]},{id:6},{id:5}].map(row=>({...base,...row}));
  assert.deepEqual(sortCandidates(input,'precision').map(row=>row.id),[2,3,5,6,4,1]);
});

test('mixed model rankings handle null LV and search model names or families',()=>{
  const base={name:'原谱',preprocessing:[],cv_f1:.8,cv_precision:.7,cv_recall:.6};
  const models=[
    {...base,id:1,n_components:null,model_kind:'rf',model_label:'RF · 200树',model_complexity:[2,200,1,0]},
    {...base,id:2,n_components:null,model_kind:'svm',model_label:'SVM · rbf · C=10',model_complexity:[1,1,10]},
    {...base,id:3,n_components:4},
    {...base,id:4,n_components:null,model_kind:'rf',model_label:'RF · 100树',model_complexity:[2,100,1,0]},
    {...base,id:5,n_components:null,model_kind:'svm',model_label:'SVM · linear · C=1',model_complexity:[1,0,1]},
  ];
  for(const key of ['balanced','precision','recall']){
    assert.deepEqual(sortCandidates(models,key).map(row=>row.id),[3,5,2,4,1]);
  }
  assert.deepEqual(filterCandidates(models,'','svm').map(row=>row.id),[2,5]);
  assert.deepEqual(filterCandidates(models,'','随机森林').map(row=>row.id),[1,4]);
  assert.deepEqual(filterCandidates(models,'','100树').map(row=>row.id),[4]);
});

test('full ranking filters metadata and pages in groups of twenty',()=>{
  assert.equal(candidatePage(rows,0).length,20);
  assert.equal(candidatePage(rows,1)[0].id,21);
  assert.equal(candidatePage(rows,11).length,5);
  assert.deepEqual(filterCandidates(rows,'SG1 / L2','sg1'),rows.filter(row=>row.name==='SG1 / L2'));
  const id = '91c40554-657f-474f-9003-32c4967d0317';
  assert.equal(candidateCommand(id,225),'采用候选 225新建正式训练 '+id);
});

test('Study highlights render the highest F1 choice and the viewer renders a twenty-row page',async()=>{
  const { createServer } = await import('vite');
  const { createElement } = await import('react');
  const { renderToStaticMarkup } = await import('react-dom/server');
  const server = await createServer({server:{middlewareMode:true,watch:null,hmr:false},appType:'custom'});
  try {
    const { StudyHighlights } = await server.ssrLoadModule('/src/components/assistant/StudyCard.tsx');
    const { default: StudyLeaderboard } = await server.ssrLoadModule('/src/components/assistant/StudyLeaderboard.tsx');
    const result = {study_id:'91c40554-657f-474f-9003-32c4967d0317',best:1,recommended:15,one_se_threshold:.95,
      candidates:rows.map(row=>({...row,cv_f1_sd:.01,cv_accuracy:.9}))};
    const props = {result,enabled:true,send:()=>{}};
    const summary = renderToStaticMarkup(createElement(StudyHighlights,props));
    assert.doesNotMatch(summary,/1-SE/);
    assert.match(summary,/最高分候选/);
    assert.match(summary,/采用最高分候选并审阅训练方案/);
    const full = renderToStaticMarkup(createElement(StudyLeaderboard,props));
    assert.equal((full.match(/<tr[ >]/g)??[]).length,22);
    assert.match(full,/交叉验证表现（主要参考）.*训练拟合表现（辅助参考）.*泛化差距/s);
    assert.doesNotMatch(full,/NaN|过拟合风险/);
    const example={...result,candidates:[{...rows[0],cv_accuracy:.8043,cv_accuracy_sd:.0673,
      cv_f1:.8173,cv_f1_sd:.0605,train_accuracy:.9869,train_f1:.9885}]};
    const highlight=renderToStaticMarkup(createElement(StudyHighlights,{...props,result:example}));
    assert.match(highlight,/交叉验证准确率.*80.43%.*± 6.73%.*81.73%.*98.69%.*\+18.26.*过拟合风险/s);
    assert.match(renderToStaticMarkup(createElement(StudyLeaderboard,{...props,result:example})),/study-gap-alert"[^>]*>\+18\.26<\/td>/);
    assert.doesNotMatch(summary,/过拟合风险/);
    assert.doesNotMatch(full,/1-SE/);
    assert.match(full,/该历史寻优未保存精确率与召回率/);
    assert.match(full,/<option value="precision" disabled/);
    assert.match(full,/<option value="recall" disabled/);
    assert.match(full,/CV Macro-F1 ↓/);
    assert.match(full,/最高分/);
    assert.match(full,/225 条/);
    assert.match(full,/evaluation_target: pixel/);
    const mixed={...result,best:2,candidates:[
      rows[0],
      {...rows[1],n_components:null,model_kind:'svm',model_label:'SVM · rbf · C=10'},
      {...rows[2],n_components:null,model_kind:'rf',model_label:'RF · 100树'},
    ]};
    const mixedProps={...props,result:mixed};
    const mixedTable=renderToStaticMarkup(createElement(StudyLeaderboard,mixedProps));
    assert.match(mixedTable,/模型 \/ 参数/);
    assert.match(mixedTable,/SVM · rbf · C=10/);
    assert.match(mixedTable,/RF · 100树/);
    assert.match(mixedTable,/2 潜变量/);
    const mixedSummary=renderToStaticMarkup(createElement(StudyHighlights,mixedProps));
    assert.match(mixedSummary,/SVM · rbf · C=10/);
    assert.doesNotMatch(mixedSummary,/null 潜变量/);
  } finally {await server.close();}
});

test('sample ranking uses pooled OOF, shows both ranks and exclusions, and never mixes pixel rows',async()=>{
  const { createServer }=await import('vite');
  const { createElement }=await import('react');
  const { renderToStaticMarkup }=await import('react-dom/server');
  const server=await createServer({server:{middlewareMode:true,watch:null,hmr:false},appType:'custom'});
  try{
    const {StudyHighlights}=await server.ssrLoadModule('/src/components/assistant/StudyCard.tsx');
    const {default:Leaderboard}=await server.ssrLoadModule('/src/components/assistant/StudyLeaderboard.tsx');
    const object={sample_id:'egg-1',display_id:'egg-1',image_count:2,observations:100,valid:100,truth:1,prediction:2,
      truth_counts:{1:100},votes:{1:49,2:51},correct:false,status:'included',reasons:[]};
    const count={total:41,included:40,excluded:1,defined:true,missing_classes:[],exclusion_counts:{tie:1},rows:[object],metrics:null};
    const candidate={id:2,name:'原谱',preprocessing:[],n_components:2,evaluation_target:'sample',cv_f1:.65,cv_precision:.64,cv_recall:.68,cv_accuracy:.7,
      fold_f1_mean:.64,fold_f1_sd:.2,pixel_oof_f1:.82,pixel_rank:1,sample_rank:2,rank_change:-1,
      sample_oof:count,sample_folds:[{...count,fold:1,defined:false,missing_classes:[2]}]};
    const invalid={...candidate,id:3,name:'invalid-sample',cv_f1:undefined,error:'sample_metric_undefined',sample_rank:undefined,rank_change:null};
    const pixel={id:99,name:'do-not-mix-pixel',n_components:1,preprocessing:[],cv_f1:1};
    const result={study_id:'study',evaluation_target:'sample',scoring:'pooled_oof_sample_macro_f1',best:2,recommended:2,
      sample_evaluation:{mode:'IMAGE',minimum_valid:100},
      one_se_threshold:null,classes:{1:'受精',2:'未受精'},candidates:[candidate,invalid,pixel]};
    assert.deepEqual(compatibleCandidates(result).map(row=>row.id),[2,3]);
    const html=renderToStaticMarkup(createElement(Leaderboard,{result,enabled:true,send:()=>{}}));
    assert.match(html,/实物 OOF 精确率/);assert.match(html,/实物 OOF 召回率/);assert.doesNotMatch(html,/1-SE|该历史寻优/);
    assert.match(html,/evaluation_target: sample/);assert.match(html,/实物 n=41/);assert.match(html,/40 \/ 41/);
    assert.match(html,/有效观测阈值 N=100/);assert.match(html,/不等于全部前景像元/);
    assert.match(html,/pooled OOF/);assert.match(html,/观测／实物排名/);assert.match(html,/下降 1 名/);
    assert.match(html,/预测平票/);assert.match(html,/缺少类别 未受精/);assert.match(html,/sample_metric_undefined/);
    assert.match(html,/egg-1/);assert.doesNotMatch(html,/do-not-mix-pixel|仅看达到 1-SE|1-SE 推荐/);
    const summary=renderToStaticMarkup(createElement(StudyHighlights,{result,enabled:true,send:()=>{}}));
    assert.match(summary,/实物 pooled OOF 最高分/);assert.doesNotMatch(summary,/CV Macro-F1.*±|1-SE 推荐/);
    assert.doesNotMatch(summary,/泛化差距/);
    const tiedObject={...object,prediction:null,correct:false,reasons:['tie']};
    const fixedCount={...count,included:41,excluded:0,exclusion_counts:{},tie_policy:'count_as_error',
      failure_counts:{tie:1},rows:[tiedObject]};
    const fixed={...result,scoring:'pooled_oof_sample_macro_f1_fixed_cohort_v2',
      candidates:[{...candidate,sample_oof:fixedCount,sample_folds:[]}]};
    const fixedHtml=renderToStaticMarkup(createElement(Leaderboard,{result:fixed,enabled:true,send:()=>{}}));
    assert.match(fixedHtml,/所有候选使用相同评价总体/);assert.match(fixedHtml,/平票保留并计识别失败/);
    assert.match(fixedHtml,/预测平票 1 个/);assert.match(fixedHtml,/无唯一类别/);
    assert.doesNotMatch(fixedHtml,/平票排除|可能使候选覆盖率不同/);

    const {SavedStudy}=await server.ssrLoadModule('/src/components/project-results/ResultDetail.tsx');
    const pixelSaved=renderToStaticMarkup(createElement(SavedStudy,{data:{study_id:'p1',best:133,recommended:133,
      one_se_threshold:null,evaluation_target:'pixel',scoring:'fold_mean_macro_f1',
      candidates:[{id:133,name:'SG1 / SNV',n_components:6,preprocessing:[],cv_f1:.8173,cv_f1_sd:.0605,
        cv_precision:.82,cv_precision_sd:.05,cv_recall:.81,cv_recall_sd:.05,
        cv_accuracy:.8043,cv_accuracy_sd:.0673,train_f1:.9885,train_accuracy:.9869}]}}));
    assert.match(pixelSaved,/交叉验证准确率.*80\.43%.*± 6\.73%.*98\.69%.*\+18\.26.*过拟合风险/s);
    assert.match(pixelSaved,/交叉验证表现（主要参考）.*训练拟合表现（辅助参考）.*study-gap-alert"[^>]*>\+18\.26<\/td>/s);
    assert.doesNotMatch(pixelSaved,/采用最高分候选|>采用</);
    const sampleSaved=renderToStaticMarkup(createElement(SavedStudy,{data:fixed}));
    assert.match(sampleSaved,/实物 pooled OOF 最高分.*>状态<.*>有效</s);
    assert.doesNotMatch(sampleSaved,/泛化差距|>采用</);
    const regSaved=renderToStaticMarkup(createElement(SavedStudy,{data:{study_id:'r1',task_type:'regression',best:1,recommended:1,
      one_se_threshold:.52,candidates:[{id:1,name:'原谱',model_label:'PLSR · LV 2',preprocessing:[],cv_rmse:.45,cv_rmse_sd:.03,cv_r2:.91,cv_mae:.32,cv_rpd:3.4}]}}));
    assert.match(regSaved,/回归寻优 · CV RMSE 升序.*0\.4500 ± 0\.0300/s);
    assert.doesNotMatch(regSaved,/泛化差距|evaluation_target: pixel|>采用/);
  }finally{await server.close();}
});
