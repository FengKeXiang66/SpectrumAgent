import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import test from 'node:test';
import React from 'react';
import ts from 'typescript';
import { preprocessClient } from '../src/components/preprocess/api.ts';

const source=ts.createSourceFile('ResultCard.tsx',readFileSync(new URL('../src/components/assistant/ResultCard.tsx',import.meta.url),'utf8'),ts.ScriptTarget.Latest,true,ts.ScriptKind.TSX);
const fn=source.statements.find(n=>ts.isFunctionDeclaration(n)&&n.name?.text==='RunExport');
assert.ok(fn);
const actual=ts.transpileModule(fn.getText(source).replace('export function','function'),{
  compilerOptions:{target:ts.ScriptTarget.ES2022,module:ts.ModuleKind.None,jsx:ts.JsxEmit.React}
}).outputText;
function harness(fail=false){
  const states=[],requests=[];let cursor=0;
  const useState=initial=>{const i=cursor++;if(!(i in states))states[i]=initial;return [states[i],v=>states[i]=v];};
  const client=preprocessClient(async(_,{request})=>{requests.push(request);if(fail)throw new Error('snapshot changed');return {export_id:'instance',scope:request.scope,format:request.format};});
  const component=new Function('React','useState','preprocessing','ExportFiles',`${actual};return RunExport;`)(React,useState,client,()=>null);
  const render=()=>{cursor=0;return component({runId:'frozen-run'});};
  function elements(node,type){return !node||typeof node!=='object'?[]:[...(node.type===type?[node]:[]),...React.Children.toArray(node.props?.children).flatMap(n=>elements(n,type))];}
  return {render,requests,states,elements};
}

test('actual controls separate range and format, submit and retain instance download',async()=>{
  const h=harness();let view=h.render();
  let selects=h.elements(view,'select');
  assert.equal(selects[0].props.value,'full_cube');assert.equal(selects[1].props.value,'envi');assert.equal(selects[1].props.disabled,true);
  await h.elements(view,'button')[0].props.onClick();
  // onClick starts create asynchronously; flush its promise continuation.
  await new Promise(resolve=>setImmediate(resolve));
  assert.deepEqual(h.requests[0],{op:'export',run_id:'frozen-run',scope:'full_cube',format:'envi',precision:'float64'});
  for(const format of ['csv','npz','mat']){
    selects=h.elements(h.render(),'select');selects[0].props.onChange({target:{value:'table'}});
    selects=h.elements(h.render(),'select');assert.equal(selects[1].props.disabled,false);
    selects[1].props.onChange({target:{value:format}});
    h.elements(h.render(),'button')[0].props.onClick();await new Promise(resolve=>setImmediate(resolve));
    assert.deepEqual(h.requests.at(-1),{op:'export',run_id:'frozen-run',scope:'table',format,precision:'float64'});
    assert.equal(h.states[3],'instance');
  }
  h.elements(h.render(),'select')[2].props.onChange({target:{value:'float32_lossy'}});
  h.elements(h.render(),'button')[0].props.onClick();await new Promise(resolve=>setImmediate(resolve));
  assert.equal(h.requests.at(-1).precision,'float32_lossy');
});

test('actual callback exposes server snapshot failure without an instance',async()=>{
  const h=harness(true);h.elements(h.render(),'button')[0].props.onClick();
  await new Promise(resolve=>setImmediate(resolve));
  assert.equal(h.states[3],'');assert.equal(h.states[4],'snapshot changed');assert.equal(h.states[5],false);
});
