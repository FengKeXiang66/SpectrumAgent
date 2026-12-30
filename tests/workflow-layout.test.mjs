import assert from 'node:assert/strict';
import test from 'node:test';
import {createElement as h} from 'react';
import {renderToStaticMarkup} from 'react-dom/server';
import {createServer} from 'vite';
import {compareClasses,displayScore} from '../src/components/assistant/class-order.ts';

test('natural class order keeps both axes, failures and original class IDs aligned',()=>{
  assert.deepEqual(['样品10','样品2','PP','PET','PE','10','2'].sort(compareClasses),['2','10','PE','PET','PP','样品2','样品10']);
  const score={confusion_labels:[1,2],confusion:[[51,0],[6,45]],confusion_unclassified:[1,3],
    per_class:[{name:'6',label:1},{name:'4',label:2}]};
  const sorted=displayScore(score,{1:'6',2:'4'});
  assert.deepEqual(sorted.confusion,[[45,6],[0,51]]);
  assert.deepEqual(sorted.confusion_unclassified,[3,1]);
  assert.deepEqual(sorted.per_class.map(row=>row.label),[2,1]);
  assert.deepEqual(score.confusion_labels,[1,2]);
});

test('a single conversation uses the tools and context sidebar; Project CSV links back to conversational sampling',async()=>{
  const server=await createServer({server:{middlewareMode:true,watch:null,hmr:false},appType:'custom'});
  try{
    const {default:AssistantBar}=await server.ssrLoadModule('/src/components/assistant/AssistantBar.tsx');
    const {default:useSession}=await server.ssrLoadModule('/src/components/assistant/useSession.ts');
    const {default:S01}=await server.ssrLoadModule('/src/screens/S01.tsx');
    const {default:SpectralTablesPanel,CsvTableActions}=await server.ssrLoadModule('/src/components/assistant/SpectralTablesPanel.tsx');
    let base;
    function Probe(){base=useSession({enabled:true,generation:1});return null;}
    renderToStaticMarkup(h(Probe));
    const session={...base,projectId:'project',canSend:true,projects:[{id:'project',name:'测试'}]};
    const render=(patch={})=>renderToStaticMarkup(h(AssistantBar,{session:{...session,...patch},
      onHistory(){},onViewer(){},onOpenExtraction(){}}));
    const created=revision=>({event:'step',data:{status:'ok',tool:'experiments.csv_training_created',
      result_summary:{target_session_id:'other-chat',revision,table_id:'abc12345-xyz'}}});
    const linked=render({state:{...base.state,entries:[{event:'user',data:{content:'另建'}},created(1),created(2),
      {event:'done',data:{content:'已核对'}}]}});
    assert.equal(linked.match(/打开新方案/g)?.length,1);
    assert.match(linked,/表 abc12345.*打开新方案.*第 2 版/);
    assert.doesNotMatch(linked,/开始训练|确认训练|编辑预处理参数/);
    const welcome=render();
    assert.match(welcome,/今天想分析什么数据？.*项目 · 测试/s);
    assert.match(welcome,/<button[^>]*>选择目录导入数据<\/button>/);
    assert.match(welcome,/<button[^>]*>发送<\/button>/);

    const intake={id:'intake',stage:'imported',image_count:2,image_names:[],annotation_names:[],classes:[],
      paired_count:0,missing_count:0,issue_count:0,imported_count:2,ready_count:2};
    const study={event:'step',data:{tool:'experiments.study_preview',status:'ok',result_summary:{
      study_preview_id:'study',study_confirm:'确认探索性寻优',study_overview:'核对 Study 配置'}}};
    const cards=[{event:'done',data:{data_intake:intake,content:'已导入'}},
      {event:'user',data:{content:'发起寻优'}},study,{event:'clarify',data:{question:'请确认'}}];
    const historyOnly=render({state:{...base.state,entries:cards}});
    const grid={folds:3,seed:42,prepCount:15,modelCount:6,grouping:'同图非独立',scoring:'观测级折均值',
      preparations:[['光谱变换',['原谱','SG 1 阶导 · 窗口 9']]],models:[['SVM 线性核',['C = 0.1','C = 1']]],
      notice:'留出测试集不参与寻优',planNotice:'当前步骤只允许准备或审阅，不能执行。'};
    const structured=structuredClone(cards);
    structured[2].data.result_summary.study_grid_json=JSON.stringify(grid);
    const workflow_state={stage:'study_preview',training_draft:{revision:3},study:{study_id:'study',preview_pending:true},
      active_confirmation:{kind:'study',review_token:'study',revision:3}};
    const preview=render({state:{...base.state,entries:structured},active:{id:'chat',workflow_state}});
    assert.match(preview,/90 个候选.*15 组预处理 × 6 组模型.*3 折交叉验证.*同图非独立.*当前步骤只允许准备或审阅.*SG 1 阶导.*SVM 线性核.*留出测试集不参与寻优/s);
    assert.match(preview,/<button class="draft-primary">确认探索性寻优<\/button>/);
    assert.doesNotMatch(historyOnly,/<button[^>]*>确认探索性寻优<\/button>/);
    assert.doesNotMatch(preview,/study_grid_json/);
    assert.doesNotMatch(historyOnly,/<button(?![^>]*disabled)[^>]*>配置预处理与训练<\/button>/);
    const html=render({state:{...base.state,entries:cards},activeSessionId:'chat',
      active:{id:'chat',project_id:'project',current_intake:intake,workflow_state}});
    assert.match(html,/<button(?![^>]*disabled)[^>]*>配置预处理与训练<\/button>/);
    assert.match(html,/<button(?![^>]*disabled)[^>]*>打开采样卡<\/button>/);
    assert.match(html,/<button class="draft-primary">确认探索性寻优<\/button>/);
    assert.match(html,/改为实物评分（需已声明定义）/);
    assert.match(html,/改为观测评分/);
    assert.doesNotMatch(html,/workflow-review|独立光谱提取导出/);
    const followup=[...cards,{event:'user',data:{content:'查看 "D:/目录/样品.mat"'}},
      {event:'done',data:{content:'**补充说明**'}}];
    const pendingStudy=render({state:{...base.state,entries:followup},active:{id:'test',workflow_state:{
      stage:'study_preview',study:{study_id:'study',preview_pending:true},active_confirmation:{kind:'study',review_token:'study'}
    }}});
    assert.match(pendingStudy,/<button class="draft-primary">确认探索性寻优<\/button>/);
    assert.match(pendingStudy,/title="D:\/目录\/样品.mat"/);
    assert.match(pendingStudy,/<strong>补充说明<\/strong>/);
    const retained=[...cards,{event:'user',data:{content:'不变'}},{event:'step',data:{
      tool:'experiments.study_preview_retained',status:'ok',result_summary:{retained_study_preview_id:'study'}}},
      {event:'done',data:{content:'继续使用上一份方案'}}];
    assert.match(render({state:{...base.state,entries:retained},active:{id:'chat',workflow_state}}),/<button class="draft-primary">确认探索性寻优<\/button>/);

    for(const pending of [{check_id:'check',tool:'experiments.draft_update',reason:'核对实验参数',summary:{}},
      {plan_id:'plan',reason:'核对计划',steps:[]}]){
      const event='plan_id' in pending?'plan':'human_check';
      const timeline=[{event:'user',data:{content:'导入数据'}},{event,data:pending},
        {event:'user',data:{content:'后面的消息'}},{event:'done',data:{content:'后面的回复'}}];
      const check=render({state:{...base.state,entries:timeline,pending}});
      const position=check.indexOf('data-event="pending-action"');
      assert.ok(position>check.indexOf('aria-label="对话记录"')&&position<check.indexOf('后面的消息'));
      assert.match(check,/<button(?![^>]*disabled)[^>]*>批准<\/button>/);
      assert.match(check,/<button[^>]*>拒绝<\/button>/);
    }

    const page=renderToStaticMarkup(h(S01,{session}));
    assert.match(page,/aria-label="工作区视图"/);
    assert.match(page,/>对话<.*>项目光谱表<.*>历史与模型<.*>查看器<.*>上下文</s);
    const right=page.slice(page.indexOf('<aside class="assistant-s01-right"'));
    assert.match(right,/aria-label="工作侧栏".*>算子与工具<.*>对话上下文<.*aria-label="科研对象目录".*aria-label="搜索对话对象"/s);
    assert.match(right,/aria-label="当前对话对象".*class="workflow-guide".*<summary>相关操作<\/summary>/s);
    assert.doesNotMatch(right,/aria-label="工作进度"|工作流模式|分析流程|独立光谱提取导出/);
    const tables=renderToStaticMarkup(h(SpectralTablesPanel,{session,onSampling(){}}));
    assert.match(tables,/从已标注 ENVI 采样提取新表/);
    assert.doesNotMatch(tables,/独立光谱提取导出|区域中心像元/);
    const calls=[];
    const actions=CsvTableActions({table:{id:'table',has_target:true},disabled:false,
      send:action=>calls.push(action),onConversation:()=>calls.push('conversation'),onPreview(){}});
    for(const button of actions.props.children.slice(0,2))button.props.onClick();
    assert.deepEqual(calls,['conversation',{kind:'csv_start_training',table_id:'table'},
      'conversation',{kind:'inference_from_csv',table_id:'table'}]);
  }finally{await server.close();}
});

test('CSV preview keeps statistics and row identifiers readable',async()=>{
  const server=await createServer({server:{middlewareMode:true,watch:null,hmr:false},appType:'custom'});
  try{
    const {CsvDatasetPreview,csvMissingSummary}=await server.ssrLoadModule('/src/components/assistant/CsvDatasetPreview.tsx');
    const source='486a7698-0090-4a6c-b8a1-30153ce87251';
    const rowId='1f3a7a5b-b21d-4488-be65-31900a973127';
    const missing={rows_with_missing:0,all_missing_columns:[],infinity_count:0,missing_per_column:Array(200).fill(0)};
    const data={metadata:{missing,targets:{kind:'regression',unit:'%'},rows:{sample_ids:['01','01',null],source_ids:['a','a','b']},csv:{feature_columns:['1120 nm']}},preview:[{
      info:{row_id:rowId,region_id:'ROI-1',source_id:source,y:'PE'},features:['0.123']}]};
    const preview=renderToStaticMarkup(h(CsvDatasetPreview,{data,sourceNames:new Map([[source,'PE_01']])}));
    assert.match(preview,/连续目标回归 · % · 1 个不同样品编号 · 2 个来源/);
    assert.match(preview,/<p>缺失与异常统计：无缺失值（0 行缺失，0 列全缺失）<\/p>/);
    assert.match(preview,/<details class="csv-missing-detail"><summary>查看原始缺失统计明细<\/summary><pre>.*0,\s+0,\s+0,/s);
    assert.match(preview,/<th>来源<\/th><th>目标（y）<\/th><th>区域<\/th><th>1120 nm<\/th>/);
    assert.ok(preview.includes(`<td title="${source}">PE_01</td>`));
    assert.ok(preview.includes(`<td title="${rowId}">${rowId.slice(0,10)}…</td>`));
    assert.match(csvMissingSummary({...missing,rows_with_missing:3,all_missing_columns:[1],infinity_count:2}),/3 行缺失，1 列全缺失，2 个无穷值/);
  }finally{await server.close();}
});
