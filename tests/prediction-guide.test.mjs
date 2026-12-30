import assert from 'node:assert/strict';
import test from 'node:test';
import {createElement} from 'react';
import {renderToStaticMarkup} from 'react-dom/server';
import {createServer} from 'vite';
import {currentPredictionOptions, predictionDecision, predictionCounts} from '../src/components/assistant/prediction-guide.ts';

const proposal = {editable:true, ready:true, revision:3, review_token:'r', state:'draft'};
const card = {model_id:'model', requirements:'200 个波段',
  choices:[{id:'test', name:'光谱表', label:'18 行', note:'仅供复核'}], rejected:['含留出数据']};
const step = (tool, result_summary={}) => ({event:'step', data:{status:'ok', tool:'experiments.'+tool, result_summary}});
const options = step('prediction_options', {prediction_options_json:JSON.stringify(card)});

test('only an explicit confirmation of the current reviewed draft submits a prediction', () => {
  for(const text of ['确认预测','请确认开始预测！','确认推理']) {
    assert.deepEqual(predictionDecision(text,proposal,true),{kind:'inference_confirm',revision:3,review_token:'r'});
  }
  for(const text of ['不确认预测','确认预测了吗','预测新数据','确认预测？','先确认预测，再导出']) {
    assert.equal(predictionDecision(text,proposal,true),undefined);
  }
  assert.equal(predictionDecision('确认预测',proposal,false),undefined);
  for(const patch of [{review_token:''},{revision:0},{state:'running'},{editable:false},{run_id:'job'},{ready:false},{probe_id:'p'}]) {
    assert.equal(predictionDecision('确认预测',{...proposal,...patch},true),undefined);
  }
});

test('old project choices cannot reappear after changing model, closing or starting a draft', () => {
  assert.deepEqual(currentPredictionOptions([options,{event:'answer'}]),{card,index:0});
  for(const next of ['inference_run','inference_presentation','inference_cancel','history_select','run','tables_list']){
    assert.equal(currentPredictionOptions([options,step(next)]),undefined);
  }
  assert.equal(currentPredictionOptions([options,step('prediction_options',{prediction_options_json:'{}'})]),undefined);
});

test('inline picker and checked counts render without treating a distribution as accuracy', async () => {
  const server=await createServer({server:{middlewareMode:true,watch:null,hmr:false},appType:'custom'});
  try{
    const {PredictionChoices}=await server.ssrLoadModule('/src/components/assistant/PredictionPicker.tsx');
    const {PredictionOverview}=await server.ssrLoadModule('/src/components/assistant/InferenceTaskCard.tsx');
    const menu=renderToStaticMarkup(createElement(PredictionChoices,{card,disabled:false}));
    for(const word of ['仅供复核','选择新 CSV','含留出数据'])assert.ok(menu.includes(word));
    const result={classes:{1:'甲',2:'乙'},files:[
      {classified:4,excluded:0,counts:{1:3,2:1}},{classified:1,excluded:0,counts:{2:1}}]};
    assert.deepEqual(predictionCounts(result.classes,result.files).map(c=>c.count),[3,2]);
    const render=()=>renderToStaticMarkup(createElement(PredictionOverview,{result}));
    assert.match(render(),/60.0%.*无法评价精度/);
    assert.doesNotMatch(render(),/准确率/);
    result.files[0].row_counts={matched_truth_rows:4};
    result.metrics={accuracy:.75,n:4};
    assert.match(render(),/4 条已知标签.*75.00%/);
    result.metrics.per_class=[{name:'甲',support:2,recall:1},{name:'乙',support:2,recall:.5}];
    assert.match(render(),/核对乙.*识别出 1 条.*50.00%/);
    result.metrics.per_class[0].support=3;
    assert.doesNotMatch(render(),/核对乙/);
  }finally{await server.close();}
});
