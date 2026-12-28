import test from 'node:test';
import assert from 'node:assert/strict';
import {createElement as h} from 'react';
import {renderToStaticMarkup as render} from 'react-dom/server';
import {createServer} from 'vite';

test('spatial preview assigns whole regions by centroid and flags crossings', async t=>{
  const server=await createServer({server:{middlewareMode:true,watch:null,hmr:false},appType:'custom'});
  t.after(()=>server.close());
  const {default:Card,classify}=await server.ssrLoadModule('/src/components/assistant/SpatialSplitCard.tsx');
  const items=[[1,6,0,5,2,7],[4,2,3,0,6,4],[8,5,7,4,9,6]];
  assert.deepEqual(classify(items,0,4,true),{tests:1,crossing:1,colors:[0,2,3,1]});
  assert.deepEqual(classify(items,1,4,false),{tests:2,crossing:0,colors:[0,2,1,2]});
  const settings={axis:'horizontal',basis:'annotations',position:.2,test_side:'before',overrides:{2:.3}};
  const card={spatial_json:JSON.stringify(settings),image_count:7,image_number:2,invalid_images:'2'};
  const html=render(h(Card,{sessionId:'a',card}));
  const reserved=render(h(Card,{sessionId:'a',card:{...card,image_numbers:[2,5],image_count:2}}));
  assert.match(reserved,/图片 #2 · 1 \/ 2/);
  assert.match(html,/距上边 30% · 上侧测试/);
  assert.match(html,/第 2 张有一侧为空/);
  assert.match(html,/disabled=""[^>]*>应用划分到训练方案/);
  // Train-only (no_test=true) spatial split card uses holdout-only terminology without test labels.
  const holdoutHtml=render(h(Card,{sessionId:'a',card:{...card,no_test:true,training_regions:345,test_regions:169,invalid_images:''}}));
  assert.match(holdoutHtml,/距上边 30% · 上侧留出（不设测试集）/);
  assert.match(holdoutHtml,/全部 · 训练 345 \/ 留出 169 个区域 · 仅训练定型（留出区不参与测试，可供推理）/);
  assert.doesNotMatch(holdoutHtml,/上侧测试|同图探索性评价/);
  const {default:Bar}=await server.ssrLoadModule('/src/components/assistant/AssistantBar.tsx');
  const {default:useSession}=await server.ssrLoadModule('/src/components/assistant/useSession.ts');
  function Chat({applied}){
    const base=useSession({enabled:true,generation:1});
    const entries=['older','latest'].map(spatial_id=>({event:'step',data:{tool:'experiments.workspace_split',
      status:'ok',result_summary:{...card,spatial_id,spatial_revision:3}}}));
    if(applied) entries.push({event:'step',data:{tool:'experiments.draft_presentation',status:'ok',result_summary:{draft_revision:4}}});
    return h(Bar,{session:{...base,active:{id:'chat'},projectId:'project',canSend:true,state:{...base.state,entries}}});
  }
  assert.equal(render(h(Chat,{applied:false})).split('图内空间划分 · 预览').length,2);
  assert.doesNotMatch(render(h(Chat,{applied:true})),/图内空间划分 · 预览/);
});
