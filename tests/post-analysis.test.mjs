import assert from 'node:assert/strict';
import test from 'node:test';
import {createElement} from 'react';
import {renderToStaticMarkup} from 'react-dom/server';
import {createServer} from 'vite';
import {analysisGuide,reportPreview} from '../src/components/assistant/analysis-guide.ts';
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
  const {default:Bar}=await vite.ssrLoadModule('/src/components/assistant/AssistantBar.tsx');
  const {default:useSession}=await vite.ssrLoadModule('/src/components/assistant/useSession.ts');
  const reply={event:'done',data:{content:'已准备好'}};
  const training={active:true,revision:4,run_status:'idle'};
  const report=[step(meta),step({draft_revision:4,csv_selection:true,needs_test:false},'experiments.draft_presentation'),reply];
  const preview=[step({...meta,analysis_profile_id:'current',study_preview_id:'study',training_revision:4},
                      'experiments.study_preview'),reply];
  const actions=[],messages=[];
  function composer(entries,content){
    const workflow_state={stage:'training_draft',training_draft:training};
    if(entries===preview)Object.assign(workflow_state,{study:{study_id:'study',preview_pending:true},
      active_confirmation:{kind:'study',revision:4,review_token:'study'}});
    const buttons=new Map();
    let form;
    function find(el){
      if(Array.isArray(el))return el.forEach(find);
      if(!el?.props)return;
      if(el.props.id==='assistant-compose-form')form=el;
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
    [report,['下一步？','请 AI 解读 A 报告','调整预处理','查看训练方案','预览对比方案','比较原谱和 SNV']],
    [preview,['确认运行对比！','取消对比','返回训练方案','先别运行，解释一下分组']],
  ]){
    for(const content of inputs)composer(entries,content).submit();
    assert.deepEqual(messages.splice(0),inputs);
    assert.deepEqual(actions,[]);
  }
  composer(report,'').click('预览对比方案');
  composer(preview,'').click('确认运行对比');
  composer(preview,'').click('返回训练方案');
  assert.deepEqual(actions,[{kind:'study_profile_preview',profile_id:'current',revision:4},
    {kind:'study_confirm',study_preview_id:'study'},{kind:'study_cancel',study_preview_id:'study'}]);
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
