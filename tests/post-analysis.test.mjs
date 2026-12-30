import assert from 'node:assert/strict';
import test from 'node:test';
import {createElement} from 'react';
import {renderToStaticMarkup} from 'react-dom/server';
import {createServer} from 'vite';
import {analysisGuide,reportPreview} from '../src/components/assistant/analysis-guide.ts';
import {workflowGuide} from '../src/components/assistant/workflow-guide.ts';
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

test('report and comparison buttons use bound actions, while typed messages reach the Agent unchanged',async t=>{
  const vite=await createServer({server:{middlewareMode:true,watch:null,hmr:false},appType:'custom'});
  t.after(()=>vite.close());
  const {default:Bar,DraftCard}=await vite.ssrLoadModule('/src/components/assistant/AssistantBar.tsx');
  const {default:useSession}=await vite.ssrLoadModule('/src/components/assistant/useSession.ts');
  const reply={event:'done',data:{content:'已准备好'}};
  const training={active:true,revision:4,run_status:'idle'};
  const report=[step(meta),step({draft_revision:4,csv_selection:true,needs_test:false},'experiments.draft_presentation'),reply];
  const preview=[step({...meta,analysis_profile_id:'current',study_preview_id:'study',training_revision:4},
                      'experiments.study_preview'),reply];
  const search=[step({...preview[0].data.result_summary,analysis_search:true},'experiments.study_preview'),reply];
  const grouped=[step({draft_revision:4,csv_selection:true,needs_test:true,csv_group_guide:{
    table_id:'table',kind:'source',items:['A','B','A','B'].map((label,i)=>({label,number:i+1,rows:10}))}},
    'experiments.draft_presentation'),reply];
  const adopted=[...search,step({draft_revision:4,draft_ready:true,draft_review_token:'review',
    adopted_study_id:'study'},'experiments.draft_presentation'),reply];
  const actions=[],messages=[];
  function composer(entries,content){
    const workflow_state={stage:'training_draft',training_draft:training};
    if(entries===adopted){
      workflow_state.training_draft={...training,ready:true};
      workflow_state.active_confirmation={kind:'experiment',revision:4,review_token:'review'};
    }
    if(entries===preview||entries===search)Object.assign(workflow_state,{study:{study_id:'study',preview_pending:true},
      active_confirmation:{kind:'study',revision:4,review_token:'study'}});
    const buttons=new Map();
    let form;
    function find(el){
      if(Array.isArray(el))return el.forEach(find);
      if(!el?.props)return;
      if(el.props.id==='assistant-compose-form')form=el;
      if(el.type===DraftCard)return find(DraftCard(el.props));
      if(el.type==='button')buttons.set(el.props.children,el.props);
      find(el.props.children);
    }
    function Probe(){
      const base=useSession({enabled:true,generation:1});
      const session={...base,projectId:'p',active:{id:'s',project_id:'p',workflow_state},
        state:{...base.state,entries},canSend:true,enabled:true,loading:false,content,
        setContent:assert.fail,request:assert.fail,submitComposer:text=>messages.push(text),
        sendAction:action=>actions.push(action)};
      find(Bar({session}));
      return null;
    }
    renderToStaticMarkup(createElement(Probe));
    return {submit:()=>form.props.onSubmit({preventDefault(){}}),click(label){
      const button=buttons.get(label);
      assert.ok(button&&!button.disabled,label);
      button.onClick();
    }};
  }
  for(const [entries,inputs] of [
    [report,['下一步？','请 AI 解读 A 报告','调整预处理','查看训练方案','预览对比方案','比较原谱和 SNV','预览建模与寻优方案','扩大寻优范围']],
    [grouped,['按 8:2 划分','每类留 1 组','确认划分','不要确认划分']],
    [search,['确认寻优','返回训练方案','取消寻优','确认寻优并训练']],
    [adopted,['确认开始训练','确认正式训练','采用推荐方案']],
    [preview,['确认运行对比！','取消对比','返回训练方案','先别运行，解释一下分组']],
  ]){
    for(const content of inputs)composer(entries,content).submit();
    assert.deepEqual(messages.splice(0),inputs);
    assert.deepEqual(actions,[]);
  }
  composer(report,'').click('只对比预处理');
  composer(report,'').click('预览建模与寻优方案');
  composer(search,'').click('确认寻优');
  composer(preview,'').click('确认运行对比');
  composer(preview,'').click('返回训练方案');
  composer(adopted,'').click('确认开始训练');
  assert.deepEqual(actions,[{kind:'study_profile_preview',profile_id:'current',revision:4},
    {kind:'study_model_preview',profile_id:'current',revision:4},
    {kind:'study_confirm',study_preview_id:'study'},
    {kind:'study_confirm',study_preview_id:'study'},{kind:'study_cancel',study_preview_id:'study'},
    {kind:'experiment_confirm',revision:4,review_token:'review'}]);
  assert.deepEqual(messages,[]);
  assert.equal(actionLabel(actions[0]),'预览 A 报告建议的对比方案');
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

test('model search compares each family on the same metric with separate adoption',async()=>{
  const vite=await createServer({server:{middlewareMode:true,watch:null,hmr:false},appType:'custom'});
  try{
    const {default:ModelSearchResult,recommendation}=await vite.ssrLoadModule('/src/components/assistant/ModelSearchResult.tsx');
    const {default:Preview}=await vite.ssrLoadModule('/src/components/assistant/StudyPreview.tsx');
    const grid={prepCount:2,modelCount:8,models:[['PLS-DA',[]],['收缩 LDA',[]],['随机森林',[]]],preparations:[],scoring:'观测级折均值',grouping:'按来源分组',folds:3,seed:42,notice:'仅训练数据'};
    const study={...meta,analysis_profile_id:'current',analysis_search:true,analysis_groups:12,study_grid_json:JSON.stringify(grid)};
    assert.match(renderToStaticMarkup(createElement(Preview,{study,original:'full'})),/PLS-DA、收缩 LDA、随机森林.*16 个候选.*12 个训练组.*不重新划分测试集/);
    const result={folds:3,samples:900,best:9,candidates:[
      {id:9,model_kind:'lda',preprocessing:[{op:'snv'}],cv_accuracy:.7,cv_f1:.65,cv_f1_sd:.08},
      {id:4,model_kind:'plsda',preprocessing:[],cv_accuracy:.72,cv_f1:.6,n_components:4},
      {id:2,model_kind:'plsda',preprocessing:[],cv_accuracy:.93,cv_f1:.55,n_components:2},
      {id:8,model_kind:'rf',preprocessing:[],error_code:'invalid'}]};
    const show=result=>renderToStaticMarkup(createElement(ModelSearchResult,{result,enabled:true,variant:'SNV'}));
    const html=show(result);
    assert.match(html,/建议采用 收缩 LDA · SNV.*0.650.*4 个潜变量.*1 个候选未完成验证.*采用推荐方案/s);
    assert.doesNotMatch(html,/2 个潜变量|93.0%/);
    const overfit={...result,candidates:[{...result.candidates[0],train_accuracy:.89}]};
    assert.match(show(overfit),/建议先核对.*19.00 个百分点.*过拟合/s);
    assert.equal(recommendation({...result,recommended:8}),undefined);
    const regression={task_type:'regression',samples:120,folds:2,best:1,recommended:2,candidates:[
      {id:1,model_kind:'rfr',preprocessing:[],cv_rmse:.82,cv_mae:.64},
      {id:2,model_kind:'plsr',preprocessing:[],cv_rmse:.83,cv_mae:.67,n_components:3}]};
    assert.equal(recommendation(regression).id,2);
    assert.match(show(regression),/建议采用 PLS 回归.*一个标准误.*RMSE.*MAE/s);
  }finally{await vite.close();}
});

test('side guidance follows the current report, preview, result and adoption only',()=>{
  const train={active:true,revision:4,run_status:'idle',input_kind:'csv',ready:false,needs_test:false};
  const active={training_draft:train,stage:'training_draft_incomplete'};
  const run=(entries,change={})=>workflowGuide({projectId:'p',records:[],active:{workflow_state:{...active,...change}},
    state:{entries,pending:null}});
  const card=(extra={})=>step({draft_revision:4,draft_ready:false,csv_selection:true,needs_test:false,...extra},'experiments.draft_presentation');
  const entries=[step(meta),card(),{event:'clarify'}];
  assert.equal(run(entries).actions[0].prompt,'预览建模与寻优方案');
  assert.doesNotMatch(run(entries,{training_draft:{...train,revision:5}}).note,/比较模型/);
  const proposal=step({...meta,analysis_profile_id:'current',training_revision:4,study_preview_id:'one',analysis_search:true},'experiments.study_preview');
  const study={study_id:'one',preview_pending:true};
  const preview=run([...entries,proposal],{stage:'study_preview',study,active_confirmation:{kind:'study',review_token:'one',revision:4}});
  assert.deepEqual(preview.actions.map(item=>item.label),['查看寻优方案']);
  const history=[...entries,proposal,step({study_id:'one',status:'succeeded'},'experiments.study')];
  assert.match(run(history,{study:{...study,status:'succeeded',preview_pending:false}}).note,/采用后再确认训练/);
  assert.doesNotMatch(run(history,{study:{study_id:'other',status:'succeeded'}}).note,/采用后再确认训练/);
  const adopted=card({draft_revision:5,draft_ready:true,adopted_study_id:'one',draft_review_token:'review'});
  const review=run([...history,adopted],{stage:'training_draft_ready',training_draft:{...train,revision:5,ready:true,review_token:'review'},
    active_confirmation:{kind:'experiment',review_token:'review',revision:5}});
  assert.match(review.note,/已采用方案/);
  assert.deepEqual(review.actions.map(item=>item.label),['查看训练方案']);
});
