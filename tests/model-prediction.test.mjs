import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import test from 'node:test';
import React from 'react';
import {renderToStaticMarkup} from 'react-dom/server';
import ts from 'typescript';

function component(file, deps, name='default') {
  const code=ts.transpileModule(readFileSync(new URL('../src/components/'+file+'.tsx',import.meta.url),'utf8'),{
    fileName:file+'.tsx',compilerOptions:{target:ts.ScriptTarget.ES2022,module:ts.ModuleKind.CommonJS,jsx:ts.JsxEmit.React}
  }).outputText;
  const exports={};
  new Function('React','require','exports',code)(React,name=>deps[name]??{},exports);
  return exports[name];
}

// Keep the component callbacks intact, including effect cleanup on navigation.
function mount(file,deps,props) {
  const slots=[],effects=[];
  let index=0,tree;
  const hooks={...React,useContext:ctx=>new Map(),
    useState(initial){const i=index++;if(!(i in slots))slots[i]=initial;
      return [slots[i],v=>{slots[i]=typeof v==='function'?v(slots[i]):v;}];},
    useRef(initial){return slots[index++]??={current:initial};},
    useEffect(fn,keys){const i=index++,prev=slots[i];
      if(!prev||keys.some((k,j)=>prev.keys[j]!==k))effects.push(()=>{prev?.cleanup?.();slots[i]={keys,cleanup:fn()};});}};
  const render=component(file,{...deps,react:hooks});
  async function flush(){
    for(let n=0;n<3;n++){index=0;tree=render(props);while(effects.length)effects.shift()();await new Promise(resolve=>setImmediate(resolve));}
  }
  function all(node){
    if(Array.isArray(node))return node.flatMap(all);
    return React.isValidElement(node)?[node,...all(node.props.children)]:[];
  }
  function find(match){const el=all(tree).find(match);assert.ok(el,String(match));return el.props;}
  return {flush,find,click:async label=>{
    const button=find(el=>el.type==='button'&&String(el.props.children).includes(label));
    assert.ok(!button.disabled,label);await button.onClick();await flush();
  },unmount:()=>slots.forEach(s=>s?.cleanup?.())};
}

test('class drill-down loads one verified role on demand and filters by numeric label',async()=>{
  const calls=[];
  const score={n:6,correct:4,purpose:'development_regression',evaluation_unit:'region',
    confusion_labels:[7,2],confusion:[[1,2],[0,3]],
    per_class:[{label:7,name:'甲',support:3},{label:2,name:'乙',support:3}]};
  const agent={experimentImageErrors:async(...args)=>{
    calls.push(args);
    return {...score,role:'test',rows:[
      {index:1,number:11,name:'first',label:7,n:3,correct:1,wrong:2,destinations:[{label:2,count:2}]},
      {index:1,number:11,name:'first',label:2,n:1,correct:1,wrong:0,destinations:[]},
      {index:2,number:12,name:'second',label:2,n:2,correct:2,wrong:0,destinations:[]}]};
  }};
  const view=mount('assistant/ClassScores',{'./api':{agent}},{
    role:'test',sessionId:'session',projectId:'project',score,unit:'标注区域',
    result:{experiment_id:'experiment',classes:{7:'甲',2:'乙'},image_error_roles:['test']}});
  await view.flush();
  assert.equal(calls.length,0);
  await view.click('甲');
  view.find(el=>el.type==='th'&&String(el.props.children).includes('#11'));
  view.find(el=>el.type==='td'&&el.props.children==='乙 × 2');
  await view.click('乙');
  view.find(el=>el.type==='th'&&String(el.props.children).includes('#12'));
  assert.throws(()=>view.find(el=>el.type==='td'&&el.props.children==='乙 × 2'));
  await view.click('查看全部原图');
  view.find(el=>el.type==='td'&&el.props.children==='甲 → 乙 × 2');
  view.find(el=>el.type==='td'&&[el.props.children].flat().join('')==='50.00%');
  assert.deepEqual(calls,[['project','experiment','test',true]]);
});

const result={experiment_id:'experiment',name:'含量模型',task_type:'regression',metrics:{train:{}},
  model:{model_id:'specific-model',experiment_id:'experiment',parameters:{},wavelengths_nm:[900,901]},classes:{},reserved_image_count:2,model_holdout_available:true};
const table={id:'table',name:'待测样本',n_samples:3,n_bands:2,storage_kind:'csv_v3',stage:'reflectance'};

for(const entry of ['chat','history','project'])test(entry+' uses the chosen model, table and experiment without a chat prompt',async()=>{
  const actions=[],exports=[],composer={text:'未发送',files:['keep.csv']};
  const send=action=>actions.push(action);
  const session={active:{id:'current'},canSend:true,enabled:true,state:{},content:composer.text,pendingAttachments:composer.files,
    ensureSession:async()=>'current',sendAction:send};
  let navigated=0;
  const agent={experimentResult:async()=>result,archivedExperimentResult:async()=>result,
    archivedExperimentExport:async(...args)=>{exports.push(args);return {saved:true,bytes:100};}};
  const dialog={save:async opts=>opts.defaultPath,open:async()=>null};
  const deps={'./api':{agent},'@tauri-apps/plugin-dialog':dialog,'./spectral-table-api':{spectralTables:{call:async()=>({tables:[table]})}},
    './SpectralTablesPanel':{tableLabel:t=>t.name},'./PredictionPicker':{default:'picker'}};
  let props={sessionId:'current',enabled:true,onAction:send};
  if(entry==='project'){
    const detail={item:{session_archived:true,session_id:'removed',status:'succeeded',kind:'experiment',id:'experiment'},project_id:'project',data:result};
    const page=mount('project-results/ResultDetail',{'./api':{projectResults:{detail:async()=>detail},categoryNames:{},statusNames:{},resultTime:()=>''},
      '../assistant/ExperimentResults':{default:'results'}},{projectId:'project',reference:detail.item,session,onAssistant:()=>navigated++});
    await page.flush();props=page.find(el=>el.type==='results');
  }else{
    const record={experiment_id:'experiment',name:'含量模型',status:'succeeded'};
    agent.experimentTask=async()=>({...record,task_id:'task',session_id:'current',completed_phases:[]});
    agent.experimentHistory=async()=>({items:[record],total:1});
    const source=mount('assistant/'+(entry==='chat'?'ExperimentTaskCard':'ExperimentHistory'),
      {...deps,'./ExperimentResults':{default:'results'}},{...props,taskId:'task'});
    await source.flush();
    if(entry==='history')await source.click('查看');
    props=source.find(el=>el.type==='results');
  }
  const view=mount('assistant/ExperimentResults',deps,props);
  await view.flush();
  await view.click('用此模型预测新数据');
  const picker=mount('assistant/PredictionPicker',deps,view.find(el=>el.type==='picker'));
  await picker.flush();
  await picker.click('选择文件');
  await picker.click('取消');
  await view.flush();
  assert.deepEqual(actions,[]);assert.equal(navigated,0);
  await view.click('用此模型预测新数据');
  const next=mount('assistant/PredictionPicker',deps,view.find(el=>el.type==='picker'));
  await next.flush();
  await next.click(table.name);
  assert.deepEqual(actions,[{kind:'inference_from_csv',model_id:'specific-model',table_id:'table'}]);
  assert.equal(navigated,entry==='project'?1:0);
  assert.equal(session.content,'未发送');assert.deepEqual(session.pendingAttachments,['keep.csv']);
  await view.click('用预留的');
  await view.click('预测空间留出区域');
  assert.deepEqual(actions.slice(1),[{kind:'inference_from_reserve',experiment_id:'experiment'},
    {kind:'inference_from_holdout',model_id:'specific-model'}]);
  await view.click('HTML');await view.click('ZIP');
  assert.deepEqual(exports.map(args=>args.slice(0,3)),[['current','experiment','report'],['current','experiment','bundle']]);
});

test('file selection closes without dispatch after a project switch',async()=>{
  const actions=[];
  const deps={'./spectral-table-api':{spectralTables:{call:async()=>({tables:[]})}},
    '@tauri-apps/plugin-dialog':{open:async()=>['selected.npz']}};
  const props={result,disabled:false,send:a=>actions.push(a),onClose(){}};
  const picker=mount('assistant/PredictionPicker',deps,props);
  await picker.flush();
  const read=picker.find(el=>el.type==='button'&&String(el.props.children).includes('选择文件')).onClick();
  picker.unmount();
  await read;
  assert.deepEqual(actions,[]);
  const next=mount('assistant/PredictionPicker',deps,props);
  await next.flush();await next.click('选择文件');
  assert.deepEqual(actions,[{kind:'inference_from_files',model_id:'specific-model',paths:['selected.npz']}]);
});

test('CSV model choices retain the table and explicit replacement retains the model',async()=>{
  const sent=[];
  const options=['a','b','c'].map((model_id,i)=>({model_id,name:'模型'+i,
    kind:i?'PLSR':'PLS-DA',goal:i?'预测含量（g）':'判断样品类别',score:'独立测试',spectrum:'反射率'}));
  const input={table_ids:['table'],choices:{options,spectrum:'反射率'}};
  const props={card:{revision:1,editable:true,csv_input:input,changes:[],groups:[]},active:true,canAct:true,send:a=>sent.push(a)};
  const view=mount('assistant/InferenceDraftCard',{'./DraftReview':{default:'review'},'./PredictionPicker':{ChangeTable:'replace'}},props);
  await view.flush();
  for(const goal of ['判断样品类别','预测含量（g）'])view.find(el=>el.type==='h3'&&el.props.children===goal);
  view.find(el=>el.type==='button'&&el.key==='b').onClick();
  assert.deepEqual(sent,[{kind:'inference_from_csv',table_id:'table',model_id:'b'}]);
  props.card.csv_input={table_ids:['table'],model_id:'b'};
  await view.flush();
  view.find(el=>el.type==='replace').onSelect('replacement');
  assert.deepEqual(sent.at(-1),{kind:'inference_from_csv',table_id:'replacement',model_id:'b'});
  props.active=false;
  await view.flush();
  assert.throws(()=>view.find(el=>el.type==='replace'));
});

test('prediction summaries distinguish measured values, estimates and class counts',()=>{
  const summary=component('assistant/InferenceResultsView',{react:React},'InferenceSummary');
  const render=result=>renderToStaticMarkup(React.createElement(summary,{result}));
  const regression={task_type:'regression',target_name:'水分',target_unit:'%',distribution:{
    n:2,min:1,max:3,mean:2,std:1,p5:1.1,p95:2.9,median:2}};
  assert.match(render(regression),/水分（%）/);
  assert.doesNotMatch(render(regression),/分类|未知材质|准确率|RMSE|R²/);
  assert.match(render({...regression,metrics:{n:2,rmse:0.125}}),/RMSE 0.1250/);
  const cls={task_type:'classification',kind:'csv',classes:{1:'PE'},files:[{classified:2,excluded:0,counts:{1:2}}]};
  assert.doesNotMatch(render(cls),/准确率|混淆矩阵|RMSE|回归/);
  const actual=render({...cls,metrics:{accuracy:1,n:2,correct:2,confusion_labels:[1],confusion:[[2]]}});
  assert.match(actual,/100.00%/);
  assert.match(actual,/混淆矩阵/);
  const files=[{file_index:0,name:'无标签表',classified:18,total:18,excluded:0,counts:{1:6,2:6,3:6},
    row_counts:{spectrum_rows:18,distinct_sample_ids:9,source_count:3,matched_truth_rows:0}}];
  const input={...cls,classes:{1:'甲',2:'乙',3:'丙'},model_id:'old-model',run_id:'new-task',files,metrics:{accuracy:1,n:24,correct:24}};
  assert.match(render(input),/old-mode.*new-task.*独立实物数量未知.*最高票并列/s);
  assert.doesNotMatch(render(input),/准确率/);
  assert.doesNotMatch(render({...regression,files,metrics:{rmse:1,n:24}}),/RMSE/);
  const table=component('assistant/InferenceResultsView',{react:React},'InferenceFileTable');
  const rows=()=>renderToStaticMarkup(React.createElement(table,{result:input,rows:files}));
  assert.match(rows(),/18 行光谱.*9 个不同样品编号.*3 个来源编号.*0 行匹配真值.*最高票并列/s);
  delete files[0].row_counts.matched_truth_rows;
  assert.match(rows(),/真值匹配数未知/);
});

test('archive scope uses the recorded table IDs and keeps unknown groups distinct from zero',()=>{
  const scope=component('assistant/ExperimentResults',{react:React},'ArchiveScope');
  const result={metrics:{train:{n:48},test:{n:24}},model:{csv_partition:{
    evaluation_scope:'同表留出测试',train_source_table_id:'archived',independent_test_source_table_id:'archived',
    train_groups:24,test_groups:12}}};
  const render=()=>renderToStaticMarkup(React.createElement(scope,{result}));
  assert.match(render(),/同表留出测试.*训练表 archived · 48 行 · 24 组.*测试表 archived · 24 行 · 12 组/s);
  delete result.model.csv_partition.test_groups;
  assert.doesNotMatch(render(),/24 行 · 0 组/);
});
