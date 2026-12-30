import test from 'node:test';
import assert from 'node:assert/strict';
import {createElement as h} from 'react';
import {renderToStaticMarkup as render} from 'react-dom/server';
import {createServer} from 'vite';

test('group preview stays local and the active draft shows the applicable split',async t=>{
  const server=await createServer({server:{middlewareMode:true,hmr:false,watch:null},appType:'custom'});
  t.after(()=>server.close());
  const root='/src/components/assistant/';
  const {readGroupGuide,groupPreview,recommended}=await server.ssrLoadModule(root+'group-preview.ts');
  const labels=['甲','乙','丙'];
  const items=Array.from({length:18},(_,i)=>({number:i+1,label:labels[i%3],rows:i+1}));
  const guide={items,kind:'source',table_id:'table',exploratory:true};
  const preview=s=>groupPreview(guide,s);
  assert.equal(readGroupGuide(guide),guide);
  for(const other of [null,{}, {...guide,kind:'row'}, {...guide,items:items.slice(2)}, {...guide,items:[items[0],items[0]]}])
    assert.equal(readGroupGuide(other),undefined);
  for(const selection of [recommended,{perClass:2}]){
    const p=preview(selection);
    assert.deepEqual(p.classes.map(c=>[c.train,c.test]),[[4,2],[4,2],[4,2]]);
    assert.equal(p.trainRows+p.testRows,171);
    assert.equal(p.testRows,p.testNumbers.reduce((sum,n)=>sum+n,0));
    assert.equal(p.error,'');
    assert.deepEqual(p.testNumbers,groupPreview(guide,recommended).testNumbers);
  }
  assert.deepEqual(preview({perClass:1,tail:true}).testNumbers,[16,17,18]);
  assert.equal(preview({percent:20}).testNumbers.length,3);
  assert.equal(preview({percent:20}).folds,3);
  assert.equal(preview({perClass:4}).folds,2);
  assert.equal(preview({perClass:5}).folds,0);
  assert.equal(preview({perClass:6}).folds,0);
  assert.deepEqual(preview({numbers:[3,1,2]}).testNumbers,[1,2,3]);
  for(const numbers of [[1,2],[0,1,2,3],[1,2,3,3],[1,2,3,19]])assert.ok(preview({numbers}).error);
  for(const selection of [{perClass:6},{perClass:0},{percent:100}])assert.ok(preview(selection).error);

  const {default:GroupSplitGuide}=await server.ssrLoadModule(root+'GroupSplitGuide.tsx');
  const actions=[];
  let confirm;
  function Probe(){
    const panel=GroupSplitGuide({guide,revision:4,disabled:false,send:action=>actions.push(action)});
    function find(node){
      if(Array.isArray(node))return node.forEach(find);
      if(node?.type==='button'&&node.props.children==='确认划分')confirm=node.props.onClick;
      if(node?.props)find(node.props.children);
    }
    find(panel);
    return null;
  }
  render(h(Probe));
  assert.deepEqual(actions,[]);
  confirm();
  assert.deepEqual(actions,[{kind:'csv_group_split',revision:4,table_id:'table',test_numbers:preview(recommended).testNumbers}]);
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
