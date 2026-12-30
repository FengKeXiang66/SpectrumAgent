import test from 'node:test';
import assert from 'node:assert/strict';
import {createElement as h} from 'react';
import {renderToStaticMarkup as render} from 'react-dom/server';
import {createServer} from 'vite';

test('group preview stays local and the active draft shows the applicable split',async t=>{
  const server=await createServer({server:{middlewareMode:true,hmr:false,watch:null},appType:'custom'});
  t.after(()=>server.close());
  const root='/src/components/assistant/';
  const {readGroupGuide,groupPreview,groupRequest,recommended,splitConsent}=await server.ssrLoadModule(root+'group-preview.ts');
  const labels=['甲','乙','丙'];
  const items=Array.from({length:18},(_,i)=>({number:i+1,label:labels[i%3],rows:i+1}));
  const guide={items,kind:'source',table_id:'table',exploratory:true};
  const choice=s=>groupRequest(s,guide.kind);
  const preview=s=>groupPreview(guide,choice(s));
  assert.equal(readGroupGuide(guide),guide);
  for(const other of [null,{}, {...guide,kind:'row'}, {...guide,items:items.slice(2)}, {...guide,items:[items[0],items[0]]}])
    assert.equal(readGroupGuide(other),undefined);
  for(const phrase of ['推荐划分','恢复推荐划分','每类留两组测试','每个品种留 2 张做测试','请帮我每个类别留出２组作为测试集']){
    const p=preview(phrase);
    assert.deepEqual(p.classes.map(c=>[c.train,c.test]),[[4,2],[4,2],[4,2]]);
    assert.equal(p.trainRows+p.testRows,171);
    assert.equal(p.testRows,p.testNumbers.reduce((sum,n)=>sum+n,0));
    assert.equal(p.error,'');
    assert.deepEqual(p.testNumbers,groupPreview(guide,recommended).testNumbers);
  }
  assert.deepEqual(preview('每类最后1组用于测试').testNumbers,[16,17,18]);
  assert.equal(preview('留出 20%').testNumbers.length,3);
  for(const phrase of ['按 8:2 划分','训练集和测试集按8:2划分','八二分','训练 80%，测试 20%','80：20']){
    assert.deepEqual(preview(phrase).testNumbers,preview('留出20%').testNumbers,phrase);
    assert.equal(preview(phrase).folds,3);
  }
  assert.deepEqual(preview('按七三分').testNumbers,preview('留出30%').testNumbers);
  assert.equal(preview('每类留四组').folds,2);
  assert.equal(preview('每类留五组').folds,0);
  assert.equal(preview('每类留6组').folds,0);
  assert.equal(choice('测试集和训练集按8:2划分'),undefined);
  assert.equal(splitConsent('确认划分。'),true);
  for(const phrase of ['确认划分？','不要确认划分','确认划分后训练','七三分'])assert.equal(splitConsent(phrase),false);
  assert.equal(preview('按 20% 划分测试集').testNumbers.length,3);
  assert.deepEqual(preview('第 3、1、2 组做测试').testNumbers,[1,2,3]);
  assert.deepEqual(preview('测试组：1，２，3').testNumbers,[1,2,3]);
  for(const phrase of ['测试组1、2','测试组0、1、2、3','测试组1、2、3、3','第1、2、3、19组做测试','每类留6组','每类留0组','留出100%'])
    assert.ok(preview(phrase).error,phrase);
  for(const phrase of ['恢复推荐','试试 SNV','改成 13×13','@表1 留出 20%','每类留两组可以吗','每类留2组并开始训练','不要留出20%','每类留 1 组？','确认划分','第1、2、3张做测试'])
    assert.equal(choice(phrase),undefined,phrase);
  assert.equal(groupRequest('每类留2张','batch'),undefined);
  const {DraftCard}=await server.ssrLoadModule(root+'AssistantBar.tsx');
  const card={csv_selection:true,needs_test:true,draft_revision:1,draft_ready:false,csv_group_guide:guide,
    draft_todo:'过去的通用提示',draft_summary:'方案数据',draft_images:'旧分组清单'};
  function draw(change={},props={}){
    return render(h(DraftCard,{card:{...card,...change},details:'',active:true,canAct:true,canConfirm:false,roles:{},send:assert.fail,...props}));
  }
  const html=draw();
  assert.match(html,/仅用于探索.*哪些数据留作测试.*每类留 2 组测试.*实际占 33\.3%.*训练 <b>12 组.*测试 <b>6 组.*确认划分.*查看方案与更多操作/s);
  assert.doesNotMatch(html,/开始训练|过去的通用提示|先展开分组清单/);
  assert.match(draw({}, {canAct:false}),/disabled="">确认划分/);
  for(const stale of [draw({needs_test:false}),draw({draft_awaiting_edit:true}),draw({study_preview_retained:true}),draw({}, {active:false})])
    assert.doesNotMatch(stale,/确认划分/);
  const scarce=draw({csv_group_guide:{...guide,items:items.slice(0,5)}});
  assert.match(scarce,/丙.*只有 1 个来源组/);
  assert.doesNotMatch(scarce,/确认划分/);
});
