import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import test from 'node:test';
import React from 'react';
import {renderToStaticMarkup} from 'react-dom/server';
import ts from 'typescript';

function compile(file,require){
 const code=ts.transpileModule(readFileSync(new URL(file,import.meta.url),'utf8'),{fileName:file,
  compilerOptions:{target:ts.ScriptTarget.ES2022,module:ts.ModuleKind.CommonJS,jsx:ts.JsxEmit.React}}).outputText;
 const exports={};new Function('React','require','exports',code)(React,require,exports);return exports;
}
const calls=[];
const api=compile('../src/components/project-results/api.ts',()=>({invoke:async(command,{request})=>{calls.push({command,request});return {};}}));
const item={key:'experiment:one',kind:'experiment',id:'one',category:'training',name:'PE/PET/PP 分类',status:'succeeded',created_at:'2026-12-11T00:00:00Z',session_title:'塑料材料分析',session_id:'chat'};
const page={project_id:'project-a',items:[item],total:1,offset:0,limit:20,counts:{total:1,succeeded:1,active:0,attention:0},categories:{training:1}};

test('project reads use fixed native routes without creating or depending on a current conversation',async()=>{
 await api.projectResults.list('project-a',{limit:5});await api.projectResults.detail('project-a',{kind:'experiment',id:'one'});
 await api.projectResults.plot('project-a','one','test_input.png');
 assert.deepEqual(calls.map(c=>c.request.op),['project_results','project_result','project_result_plot']);
 assert.ok(calls.every(c=>c.command==='agent_forward'&&c.request.project_id==='project-a'&&!('session_id' in c.request)));
});

test('project overview uses a fixed summary-only native route',async()=>{
 const before=calls.length;await api.projectResults.overview();
 assert.deepEqual(calls[before],{command:'agent_forward',request:{op:'projects_overview'}});
});

test('dashboard and result list display the same project records, with explicit project and source chat',()=>{
 const dashboard=compile('../src/screens/S02.tsx',name=>name==='react'?React:
   name.includes('project-results/api')?api:name.endsWith('/SmokePanel')?{default:()=>null}:{}).default;
 const html=renderToStaticMarkup(React.createElement(dashboard,{records:[],catalogPhase:'ready',catalogError:'',
  results:{data:page,loading:false,error:''},projectName:'材料项目',detail:true,overview:{data:null,loading:false,error:''}}));
 assert.match(html,/材料项目.*工作台/);assert.match(html,/PE\/PET\/PP 分类/);assert.match(html,/塑料材料分析/);
 assert.doesNotMatch(html,/回归运行概览|暂无回归运行/);
 const resultPage=compile('../src/screens/ProjectResults.tsx',name=>name==='react'?React:name.includes('useProjectResults')?{default:()=>({data:page,loading:false,error:'',refresh(){}})}:
  name.includes('/api')?api:name.includes('ResultDetail')?{default:()=>null}:{}).default;
 const result=renderToStaticMarkup(React.createElement(resultPage,{projectId:'project-a',projectName:'材料项目',generation:1,initialResult:null}));
 assert.match(result,/材料项目.*结果/);assert.match(result,/PE\/PET\/PP 分类/);assert.match(result,/塑料材料分析/);
 assert.match(result,/查看结果/);assert.doesNotMatch(result,/返回建模屏|确认训练/);
 assert.doesNotMatch(result,/value="preprocessing"/);
 assert.match(result,/value="extraction"/);
});

test('workbench starts with project cards and keeps task details behind project selection',()=>{
 const dashboard=compile('../src/screens/S02.tsx',name=>name==='react'?React:
   name.includes('project-results/api')?api:name.endsWith('/SmokePanel')?{default:()=>null}:{}).default;
 const props={projectId:'one',overview:{loading:false,error:'',refresh(){},data:{projects:[
  {id:'one',name:'塑料项目',dataset_count:11,table_count:0,model_count:2,active_count:1,attention_count:0,updated_at:'2026-12-11T00:00:00Z'},
  {id:'two',name:'鸡蛋项目',dataset_count:0,table_count:3,model_count:4,active_count:0,attention_count:1,updated_at:'2026-12-10T00:00:00Z'},
 ]}}};
 const html=renderToStaticMarkup(React.createElement(dashboard,props));
 assert.match(html,/项目工作台/);assert.match(html,/归档到本机列表/);assert.match(html,/塑料项目/);assert.match(html,/鸡蛋项目/);
 assert.match(html,/已保存模型/);assert.match(html,/进行中任务/);assert.match(html,/当前项目/);assert.match(html,/1 项需要核对/);
 assert.equal((html.match(/进入项目 →/g)??[]).length,2);assert.doesNotMatch(html,/最近任务与结果|引擎|相位/);
 const busy=renderToStaticMarkup(React.createElement(dashboard,{...props,disabled:true,openingProject:'two'}));
 assert.equal((busy.match(/class="workbench-enter" disabled=""/g)??[]).length,2);assert.match(busy,/正在打开/);
 const running=renderToStaticMarkup(React.createElement(dashboard,{...props,disabled:true}));
 assert.equal((running.match(/class="workbench-enter" disabled=""/g)??[]).length,1);
 const unavailable=renderToStaticMarkup(React.createElement(dashboard,{...props,overview:{...props.overview,data:null,error:'无法读取项目'}}));
 assert.match(unavailable,/无法读取项目/);assert.match(unavailable,/重试/);assert.doesNotMatch(unavailable,/塑料项目/);
});

test('project switch clears old results immediately and rejects a delayed prior-project response',async()=>{
 const slots=[],effects=[];let at=0,dirty=true,props={project:'project-a'},state;
 const pending=[];
 const hooks={useState(initial){const i=at++;if(!(i in slots))slots[i]=initial;return [slots[i],v=>{slots[i]=typeof v==='function'?v(slots[i]):v;dirty=true;}];},
  useEffect(fn,deps){const i=at++,previous=slots[i];if(!previous||deps.some((d,j)=>!Object.is(d,previous.deps[j])))effects.push(()=>{previous?.cleanup?.();slots[i]={deps,cleanup:fn()};});}};
 const poll=compile('../src/components/project-results/poll.ts',assert.fail);
 const hook=compile('../src/components/project-results/useProjectResults.ts',name=>name==='./poll'?poll:name==='react'?hooks:name.endsWith('/api')||name==='./api'?{projectResults:{list:project=>new Promise(resolve=>pending.push({project,resolve}))}}:
  {requestError:e=>String(e)}).default;
 // Use deterministic timers; tests explicitly trigger refresh through project changes.
 const originalDocument=Object.getOwnPropertyDescriptor(global,'document');
 const realSet=global.setTimeout,realClear=global.clearTimeout;
 global.setTimeout=()=>0;global.clearTimeout=()=>{};
 async function flush(){for(let n=0;n<10;n++){if(dirty){dirty=false;at=0;state=hook(props.project,true,1,{limit:5});while(effects.length)effects.shift()();}await new Promise(r=>setImmediate(r));if(!dirty)return;}throw Error('Hook did not settle');}
 try{
  global.document={hidden:false,addEventListener(){},removeEventListener(){}};
  await flush();assert.equal(pending[0].project,'project-a');
  props={project:'project-b'};dirty=true;await flush();assert.equal(state.data,null);assert.equal(state.loading,true);
  pending[0].resolve(page);await flush();assert.equal(state.data,null);
  pending[1].resolve({...page,project_id:'project-b',items:[],total:0});await flush();assert.equal(state.data.project_id,'project-b');assert.deepEqual(state.data.items,[]);
  props={project:'project-c'};dirty=true;await flush();pending[2].resolve(page);await flush();
  assert.equal(state.data,null);assert.ok(state.error);
 }finally{for(const slot of slots)slot?.cleanup?.();global.setTimeout=realSet;global.clearTimeout=realClear;
  if(originalDocument)Object.defineProperty(global,'document',originalDocument);else delete global.document;
 }
});
