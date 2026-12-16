import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import test from 'node:test';
import ts from 'typescript';
import React from 'react';
import {renderToStaticMarkup} from 'react-dom/server';

function compile(file, require, expose = '') {
  const source = ts.transpileModule(readFileSync(new URL('../src/components/annotation/'+file,import.meta.url),'utf8')+expose, {
    fileName:file, compilerOptions:{target:ts.ScriptTarget.ES2022,module:ts.ModuleKind.CommonJS,jsx:ts.JsxEmit.React}}).outputText;
  const exports={}; new Function('React','require','exports',source)(React,require,exports); return exports;
}
const lib=compile('evaluation-api.ts',()=>({invoke(){throw Error('unexpected IPC');}}));
test('evaluation only uses dedicated IPC and preserves scope and token',async()=>{
  const calls=[],client=lib.evaluationClient(async(command,args)=>{calls.push({command,...args});return {};});
  const scope={targets:[{cube:'only',complete:false,instances:['r-1']}]};
  await client.catalog('id',['only']);
  await client.preview('id',scope);
  await client.start('id',scope,'proof');
  await client.read('id','job',2);
  await client.locate('id','job',2);
  await client.cancel('id','job');
  assert.ok(calls.every(c=>c.command==='annotations_forward'&&c.request.op==='auto_evaluation'&&c.request.id==='id'));
  assert.deepEqual(calls.map(c=>c.request.body.action),['catalog','preview','start','read','locate','cancel']);
  assert.deepEqual(calls[2].request.body,{action:'start',scope,token:'proof'});
  assert.deepEqual(calls[4].request.body,{action:'locate',run:'job',index:2});
});

test('undefined denominators never report a measured zero or perfect score',()=>{
  assert.match(lib.ratio(0,0),/无法计算/);
  assert.equal(lib.ratio(undefined,3),'0/3 · 0.0%');
  assert.equal(lib.ratio(1,3),'1/3 · 33.3%');
});
const {Scores,Description}=compile('EvaluationDialog.tsx',name=>name==='react'?React:name.includes('evaluation-api')?lib:{},'\nexport {Scores,Description};');
test('report displays missed objects, rejected classes and actual time separately',()=>{
  const report={basis:{labels:{ab:'PP'}},summary:{geometry:{images:2,matched:2,objects:3,miss:1,candidates:2},
    methods:{archive:{counts:{known:2,matched:2,offered:1,correct:0,wrong:1,manual:1,reject:1,objects:3,candidates:2,high_vote:1},
      confusion:[{truth:'ab',guess:null,count:1}],classes:[{label:'ab',tp:0,actual:1,predicted:0}]}},
    effort:{},excluded_images:1}};
  const show=()=>renderToStaticMarkup(React.createElement(Scores,{report}));
  assert.match(show(),/2\/3 · 66.7%/);
  assert.match(show(),/PP → 拒判/);
  assert.match(show(),/每百张人工用时 缺失/);
  report.summary.effort={timed:1,per100_seconds:1200};
  assert.match(show(),/20.0 分钟/);
  assert.doesNotMatch(show(),/NaN|Infinity/);
  report.basis.scope={purpose:'test'};
  assert.match(show(),/不能据此选方法或调参/);
  assert.doesNotMatch(show(),/建议先复查分割/);
});
test('unverified model independence and missing groups are visible in preview',()=>{
  const basis={images:[],labels:{},scope:{targets:[],purpose:'validation',search:{}},
    methods:{archive:{labels:[],limitation:'仅供诊断'}},group_missing:true};
  const html=renderToStaticMarkup(React.createElement(Description,{basis}));
  assert.match(html,/仅供诊断/);
  assert.match(html,/缺少分组/);
});

test('group counts use the server identities and display the exact reference selection',()=>{
  const examples=['Straße','STRASSE'].map((object_id,i)=>({object_id,batch:i?'LOT':'lot',label_id:'pp',
    key:String(i),image:'sample'+i,region_id:'roi'+i}));
  const groups={object_id:1,batch:1};
  const basis={images:[{cube:'x',name:'test',regions:examples}],groups,labels:{pp:'PP',ps:'PS'},
    scope:{targets:[{instances:['a','b']}],purpose:'validation',grouping:'object'},
    methods:{project:{examples,groups,labels:['pp']}}};
  const html=renderToStaticMarkup(React.createElement(Description,{basis}));
  assert.match(html,/1 个已知实物 · 1 个批次/);
  assert.match(html,/2 条参考，1 个实物 · 1 个批次/);
  assert.match(html,/实际选用的参考区域/);
  assert.match(html,/PP · sample1 roi1/);
  assert.doesNotMatch(html,/PS/);
});
test('historical uncertainty is visible and suppresses method suggestions',()=>{
  const basis={images:[],labels:{},scope:{targets:[],purpose:'test',grouping:'batch'},methods:{}};
  const limitations=['无目标图缺少批次依据','请重新评估未知统计'];
  const report={basis,limitations,summary:{geometry:{images:1,miss:1},methods:{},effort:{},excluded_images:0}};
  const html=renderToStaticMarkup(React.createElement(Description,{basis,limitations}));
  assert.match(html,/role="alert"/);
  assert.match(html,/历史结果仅供追溯/);
  assert.match(html,/无目标图缺少批次依据/);
  assert.match(html,/重新评估未知统计/);
  const scores=renderToStaticMarkup(React.createElement(Scores,{report}));
  assert.match(scores,/重新评估后再作比较/);
  assert.doesNotMatch(scores,/建议先复查分割/);
});
