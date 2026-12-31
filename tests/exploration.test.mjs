import test from 'node:test';
import assert from 'node:assert/strict';
import {createElement as h} from 'react';
import {renderToStaticMarkup as render} from 'react-dom/server';
import {createServer} from 'vite';

test('exploration opens independently and renders reproducible plans and fold statistics',async t=>{
  const server=await createServer({server:{middlewareMode:true,watch:null,hmr:false},appType:'custom'});
  t.after(()=>server.close());
  const {ExploreButton,ExplorationRun,Results,instructions}=await server.ssrLoadModule('/src/components/exploration/Exploration.tsx');
  assert.match(render(h(ExploreButton,{tableId:'t'})),/AI 自由探索/);
  const {DraftCard}=await server.ssrLoadModule('/src/components/assistant/AssistantBar.tsx');
  const draft=(active,has_holdout)=>render(h(DraftCard,{card:{draft_revision:2,has_holdout,draft_ready:true,input_kind:'roi_images'},
    sessionId:'current',active,canAct:active,canConfirm:true,details:'方案',roles:{}}));
  assert.match(draft(true),/AI 自由探索/);
  assert.match(draft(true,true),/type="checkbox".*本机盲测.*已参与评估/s);
  assert.doesNotMatch(draft(true,true),/checked/);
  assert.doesNotMatch(draft(true,false)+draft(false,true)+render(h(ExploreButton,{tableId:'t'})),/本机盲测/);
  assert.doesNotMatch(draft(false),/AI 自由探索/);
  assert.doesNotMatch(draft(true),/<dialog|type="range"/);
  const status=(change)=>render(h(ExplorationRun,{busy:false,act:assert.fail,run:{
    run_id:'id',session_id:'session',created_at:new Date().toISOString(),status:'running',step_index:2,max_steps:30,
    steps:[{step_index:2,purpose:'运行基线',exit_code:null,code:'print(42)',stdout:'42',stderr:''}],...change}}));
  const running=status({});
  for(const text of ['第 2 / 30 步','停止探索','<progress','已用时','运行基线','print(42)'])assert.ok(running.includes(text));
  const done=status({status:'succeeded',has_html:true,finish_summary:{summary:'已生成',highlights:['方案一'],verified:true}});
  for(const text of ['已生成','方案一','查看 HTML 报告','打开文件位置'])assert.ok(done.includes(text));
  const blind=holdout=>status({status:'succeeded',has_html:true,holdout});
  assert.match(blind({status:'succeeded',n:12,candidates:[{name:'甲',accuracy:.5,macro_f1:.4,balanced_accuracy:.45}]}),
    /本机单次盲测，未回传模型.*50.00%.*0.4000.*45.00%/s);
  assert.match(blind({status:'succeeded',n:12,candidates:[{name:'乙',rmse:2,r2:null,mae:1}]}),/RMSE.*R² 未定义.*MAE/);
  assert.match(blind({status:'failed',reason:'脚本缺失'}),/脚本缺失.*查看 HTML 报告/s);
  const failed=status({status:'failed',error:'预算耗尽'});
  assert.match(failed,/预算耗尽.*重新探索/s);
  assert.doesNotMatch(failed,/查看 HTML 报告|打开文件位置/);
  const empty=render(h(Results,{local_label_map:{1:'红波旁',2:'铁皮卡'},report:{
    verified:false,candidates:[],summary:'本轮脚本超时',findings:[],limitations:[]}}));
  for(const text of ['本轮未产出已验证的实测方案','本轮脚本超时','1=红波旁 · 2=铁皮卡','仅本地显示'])assert.ok(empty.includes(text));
  assert.doesNotMatch(empty,/0\.0000|复制方案|<table/);
  const plan={rank:1,name:'方案甲',wavelength_range_nm:[1000,1650],excluded_ranges_nm:[{start_nm:1430,stop_nm:1475}],
    preprocessing:[{op:'SG',params:{window:9}},{op:'SNV',params:{}}],model:{name:'SVM',params:{C:1}},
    feature_selection:null,cv_metrics:{macro_f1:{mean:.8,std:.05}},train_metrics:{macro_f1:{mean:.9,std:.01}},
    repro_notes:'按训练侧拟合'};
  const config=instructions(plan);
  for(const text of ['1000–1650','1430–1475','SG window=9 → SNV','SVM C=1','按训练侧拟合'])assert.ok(config.includes(text));
  const html=render(h(Results,{report:{summary:'仅验证',findings:['水峰'],limitations:['分组风险'],candidates:[plan]}}));
  for(const text of ['仅验证','水峰','0.8000 ± 0.0500','0.9000 ± 0.0100','分组风险','复制方案配置说明'])assert.ok(html.includes(text));
  assert.doesNotMatch(html,/确认训练|写入草稿/);
});
