import test from 'node:test';
import assert from 'node:assert/strict';
import {createElement as h} from 'react';
import {renderToStaticMarkup as render} from 'react-dom/server';
import {createServer} from 'vite';

test('a reset receipt offers only source selection and is superseded by a new draft',async t=>{
  const server=await createServer({server:{middlewareMode:true,watch:null,hmr:false},appType:'custom'});
  t.after(()=>server.close());
  const {DraftCard}=await server.ssrLoadModule('/src/components/assistant/AssistantBar.tsx');
  const {draftAccess}=await server.ssrLoadModule('/src/components/assistant/ActiveActionDock.tsx');
  const state={stage:'empty',training_draft:null,training_reset_revision:3};
  const card={draft_revision:3,draft_active:true,draft_ready:false};
  const access=draftAccess(state,{train:card});
  assert.ok(access.reset && !access.current && !access.confirm);
  assert.ok(!draftAccess(state,{train:{...card,draft_revision:2}}).reset);
  assert.ok(!draftAccess({...state,training_reset_revision:null,training_draft:{revision:4,active:true}},{train:card}).reset);
  const clicks=[];
  const receipt=DraftCard({card,reset:access.reset,active:false,canAct:true,
    onSelectTraining:()=>clicks.push('images'),onTables:()=>clicks.push('tables')});
  const html=render(receipt);
  assert.match(html,/原训练方案已清空重置.*选择已标注图片建方案.*前往项目光谱表/s);
  assert.doesNotMatch(html,/历史训练方案|确认训练|编辑预处理|AI 方案探索/);
  for(const node of receipt.props.children.at(-1).props.children)node.props.onClick();
  assert.deepEqual(clicks,['images','tables']);
});

test('quick launcher distinguishes tables and explains how to restore completed drafts',async t=>{
  const server=await createServer({server:{middlewareMode:true,watch:null,hmr:false},appType:'custom'});
  t.after(()=>server.close());
  const {LauncherSources}=await server.ssrLoadModule('/src/components/exploration/Exploration.tsx');
  const a={name:'项目训练表',id:'abcd1234-0',stage:'reflectance',n_samples:80,n_bands:200};
  const b={...a,id:'9876fedc-1',stage:'raw_dn',n_samples:40,n_bands:120};
  const show=(tables,more={})=>render(h(LauncherSources,{tables,choice:'table:'+a.id,draft:null,hasCompletedTraining:true,...more}));
  const both=show([a,b]);
  assert.match(both,/项目结果与模型.*沿用归档输入建立训练草稿.*<select/s);
  assert.match(both,/<option[^>]*>光谱表 · 项目训练表 · 80 行光谱 × 200 波段 · 反射率 · abcd1234/);
  assert.match(both,/<option[^>]*>光谱表 · 项目训练表 · 40 行光谱 × 120 波段 · 原始光强 \/ DN · 9876fedc/);
  assert.match(show([a]),/ex-launcher-source.*项目训练表 · 80 行光谱 × 200 波段 · 反射率 · abcd1234/s);
  assert.doesNotMatch(show([a],{hasCompletedTraining:false})+show([],{draft:{revision:4}}),/沿用归档输入建立训练草稿/);
});

test('exploration opens independently and renders reproducible plans and fold statistics',async t=>{
  const server=await createServer({server:{middlewareMode:true,watch:null,hmr:false},appType:'custom'});
  t.after(()=>server.close());
  const {ExplorationActivity,ExploreButton,ExplorationRun,Results,instructions}=await server.ssrLoadModule('/src/components/exploration/Exploration.tsx');
  assert.match(render(h(ExploreButton,{tableId:'t'})),/AI 方案探索/);
  const button=h(ExploreButton,{sessionId:'s',revision:2,hasHoldout:true});
  const controls=render(button);
  assert.match(controls,/<details><summary>补充偏好（可选）.*最多步数.*交叉验证折数/s);
  const choices=[...controls.matchAll(/<select[^>]*>(.*?)<\/select>/gs)].map(m=>m[1]);
  assert.deepEqual(choices.map(values=>[...values.matchAll(/value="(\d+)"/g)].map(m=>Number(m[1]))),
    [Array.from({length:36},(_,i)=>i+5),Array.from({length:9},(_,i)=>i+2)]);
  assert.match(choices[0],/value="30" selected/);
  assert.match(choices[1],/value="3" selected/);
  const locked=render(h(ExplorationActivity.Provider,{value:{id:'active',setId:assert.fail}},button,h(ExploreButton,{tableId:'t'})));
  assert.equal(locked.match(/探索运行中…/g).length,2);
  assert.equal(locked.match(/<(?:button|select|input)\b[^>]* disabled/g).length,9);
  assert.doesNotMatch(controls,/ disabled/);
  const {DraftCard}=await server.ssrLoadModule('/src/components/assistant/AssistantBar.tsx');
  const draft=(active,has_holdout)=>render(h(DraftCard,{card:{draft_revision:2,has_holdout,draft_ready:true,input_kind:'roi_images'},
    sessionId:'current',active,canAct:active,canConfirm:true,details:'方案',roles:{}}));
  assert.match(draft(true),/AI 方案探索/);
  assert.match(draft(true,true),/type="checkbox".*结束后本机盲测留出集.*不回传模型，测后记为已评估/s);
  assert.doesNotMatch(draft(true,true),/checked/);
  assert.doesNotMatch(draft(true,false)+draft(false,true)+render(h(ExploreButton,{tableId:'t'})),/本机盲测/);
  assert.doesNotMatch(draft(false),/AI 方案探索/);
  assert.doesNotMatch(draft(true),/<dialog|type="range"/);
  const status=(change)=>render(h(ExplorationRun,{busy:false,act:assert.fail,run:{
    run_id:'id',session_id:'session',created_at:new Date().toISOString(),status:'running',step_index:2,max_steps:30,
    steps:[{step_index:2,purpose:'运行基线',exit_code:null,code:'print(42)',stdout:'42',stderr:''}],...change}}));
  const running=status({});
  const wrap=status({phase:'wrap_up',step_index:31});
  assert.match(wrap,/收尾 1\/2.*max="30" value="30"/s);
  assert.doesNotMatch(wrap,/31\s*\/\s*30/);
  assert.match(status({phase:'finish',step_index:33}),/提交摘要/);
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

test('exploration dock keeps only an active project run or the latest visible session result', async t=>{
  const server=await createServer({server:{middlewareMode:true,watch:null,hmr:false},appType:'custom'});
  t.after(()=>server.close());
  const {dockRun,ExplorationDock,ExplorationRun,ExplorationHistory,ExplorationToast,EXPLORATION_DISMISS_HINT}=await server.ssrLoadModule('/src/components/exploration/Exploration.tsx');
  const {TOOL_PHASES}=await server.ssrLoadModule('/src/components/assistant/sse.ts');
  assert.equal(TOOL_PHASES['experiments.workspace_split'],'正在核对并保存整图划分');
  assert.equal(TOOL_PHASES['experiments.workspace_split_preview'],'正在预览整图划分');
  const own={run_id:'r2',session_id:'s',status:'succeeded',has_html:true,created_at:new Date().toISOString(),
    step_index:2,max_steps:30,steps:[{purpose:'初筛',step_index:1,exit_code:1,duration_ms:4200,code:'print(1)'},
      {purpose:'比较模型',step_index:2,exit_code:0,duration_ms:360}]};
  const table={...own,run_id:'t',session_id:null};
  const rows=[table,own,{...own,run_id:'r1'}];
  assert.equal(dockRun(rows),undefined);
  assert.equal(dockRun(rows,'new'),undefined);
  assert.equal(dockRun(rows,'s'),own);
  for(const status of ['queued','running']){
    const current={...table,status};
    assert.equal(dockRun([own,current],'s'),current);
    assert.equal(dockRun([current]),current);
  }
  const previous=Object.getOwnPropertyDescriptor(globalThis,'sessionStorage');
  Object.defineProperty(globalThis,'sessionStorage',{configurable:true,value:{
    getItem:key=>key==='spectrum:exploration-hidden:s:r2'?'1':null}});
  t.after(()=>{if(previous)Object.defineProperty(globalThis,'sessionStorage',previous);else delete globalThis.sessionStorage;});
  assert.equal(dockRun(rows,'s'),undefined);
  assert.equal(dockRun([{...own,run_id:'r3'},...rows],'s').run_id,'r3');
  const strip=run=>render(h(ExplorationDock,{run,act:assert.fail,hide:assert.fail,busy:false}));
  assert.match(strip(own),/已生成 HTML 报告.*查看 HTML 报告.*打开文件位置.*▲ 展开.*关闭探索进度/s);
  assert.doesNotMatch(strip(own),/初筛|<select|<details/);
  const live=strip({...own,status:'running',steps:[{...own.steps[1],exit_code:null}]});
  assert.match(live,/第 2\/30 步.*比较模型.*停止.*展开/s);
  assert.doesNotMatch(live,/关闭探索进度|查看 HTML|打开文件位置/);
  for(const status of ['failed','cancelled']){
    assert.match(strip({...own,status,has_html:false}),/重新探索.*关闭探索进度/s);
  }
  const withHoldout={...own,holdout:{status:'succeeded',n:12,test_usage:'development_regression',
    candidates:[{name:'甲',accuracy:.7,macro_f1:.66,balanced_accuracy:.69}]}};
  const drawer=render(h(ExplorationRun,{run:withHoldout,dock:true,busy:false,act:assert.fail}));
  assert.match(drawer,/trial-error.*第 1 步 · 初筛.*4.2s.*succeeded.*比较模型/s);
  assert.doesNotMatch(drawer,/查看 HTML 报告|打开文件位置|本机单次盲测|<details|<pre|print\(1\)/);
  const failedHoldoutDrawer=render(h(ExplorationRun,{run:{...own,holdout:{status:'failed',reason:'脚本缺失'}},dock:true,busy:false,act:assert.fail}));
  assert.match(failedHoldoutDrawer,/本机盲测未完成.*脚本缺失/);
  const toast=render(h(ExplorationToast,{message:EXPLORATION_DISMISS_HINT}));
  assert.match(toast,/role="status".*历史与模型/s);
  assert.match(render(h(ExplorationHistory)),/本项目探索历史/);
  const {default:SpectralTablesPanel}=await server.ssrLoadModule('/src/components/assistant/SpectralTablesPanel.tsx');
  const tablesHtml=render(h(SpectralTablesPanel,{session:{enabled:true,canSend:true,projectId:'p',records:[],state:{entries:[]},
    currentEpoch:()=>1,isCurrentEpoch:()=>true,sendAction:assert.fail,ensureSession:async()=>'s',tableSaved(){}}}));
  assert.doesNotMatch(tablesHtml,/AI 方案探索/);
});

test('slash command menu exposes /探索 and parses inline arguments', async t=>{
  const server=await createServer({server:{middlewareMode:true,watch:null,hmr:false},appType:'custom'});
  t.after(()=>server.close());
  const {matchSlashQuery,filterSlashCommands,parseSlashSubmission}=await server.ssrLoadModule('/src/components/assistant/slash-commands.ts');
  assert.equal(matchSlashQuery('/'),'');
  assert.equal(matchSlashQuery('/探'),'探');
  assert.equal(matchSlashQuery('/explore 1000-1650'),null);
  assert.equal(filterSlashCommands('').length,1);
  assert.equal(filterSlashCommands('探')[0].id,'explore');
  assert.equal(filterSlashCommands('explore')[0].id,'explore');
  assert.equal(filterSlashCommands('tmp/data').length,0);
  assert.deepEqual(parseSlashSubmission('/探索 重点比较 1000-1650 nm'),{
    command:filterSlashCommands('')[0], arg:'重点比较 1000-1650 nm',
  });
  assert.equal(parseSlashSubmission('/tmp/file.csv'),null);
  const {default:MessageInput}=await server.ssrLoadModule('/src/components/assistant/MessageInput.tsx');
  const baseSession={enabled:true,state:{busy:false,pending:null},editComposer(){},setContent(){},disarm(){},draft:{text:'/'}};
  const open=render(h(MessageInput,{id:'msg',session:{...baseSession,content:'/'},onSlashCommand:()=>{}}));
  assert.match(open,/role="listbox".*aria-label="快捷指令".*\/探索.*生成离线 HTML 报告/s);
  const closed=render(h(MessageInput,{id:'msg',session:{...baseSession,content:'/tmp/data'},onSlashCommand:()=>{}}));
  assert.doesNotMatch(closed,/aria-label="快捷指令"/);
});
