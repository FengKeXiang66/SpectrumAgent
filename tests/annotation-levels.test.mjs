import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import test from 'node:test';
import React from 'react';
import {renderToStaticMarkup} from 'react-dom/server';
import ts from 'typescript';
import {LEVELS, modeTools, modeToolName} from '../src/components/annotation/annotationLevels.ts';

const source=ts.createSourceFile('AnnotationWorkbench.tsx',readFileSync(new URL(
  '../src/components/annotation/AnnotationWorkbench.tsx',import.meta.url),'utf8'),ts.ScriptTarget.Latest,true,ts.ScriptKind.TSX);
function initializer(name){
  let found;
  function visit(node){
    if(ts.isVariableDeclaration(node)&&node.name.getText(source)===name)found=node.initializer.getText(source);
    else ts.forEachChild(node,visit);
  }
  visit(source);assert.ok(found,`Missing production value: ${name}`);return found;
}
const actual=ts.transpileModule(['chooseMethod','chooseLevel','chooseTool'].map(name=>`const ${name}=${initializer(name)};`).join('\n'),{
  compilerOptions:{target:ts.ScriptTarget.ES2022,module:ts.ModuleKind.None}}).outputText;
function workbench({mode='sam',busy=false,unfinished=null}={}){
  return new Function('modeTools','mode','busy','unfinished',`
    let tab=mode,level=mode==='manual'?'L0':'L1',availableTools=modeTools(mode),tool=modeTools(mode)[0];
    const busyRef={current:busy},draft=unfinished,assistedMethod={current:mode==='manual'?'sam':mode},manualTool={current:'polygon'};
    let prompt='point',reviewOpen=true,selectedKey='old-candidate',lastGestureRef='old-gesture';const errors=[],messages=[];
    const setTab=value=>{tab=value;level=value==='manual'?'L0':value==='automatic'?'L2':'L1';availableTools=modeTools(value);};
    const setTool=value=>{tool=value;},setPrompt=value=>{prompt=value;},setReviewOpen=value=>{reviewOpen=value;};
    const setSelectedKey=value=>{selectedKey=value;},setLastGestureRef=value=>{lastGestureRef=value;};
    const setError=value=>errors.push(value),setMessage=value=>messages.push(value),setDraft=()=>{};
    ${actual}
    return {chooseMethod,chooseLevel,chooseTool,errors,messages,
      get state(){return {tab,tool,prompt,level,reviewOpen,selectedKey,lastGestureRef};}};
  `)(modeTools,mode,busy,unfinished);
}

test('manual and assisted groups expose only compatible tools with accurate names',()=>{
  assert.deepEqual(modeTools('manual'),['brush','polygon','erase']);
  assert.deepEqual(modeTools('sam'),['diffuse','erase']);
  assert.deepEqual(modeTools('superpixels'),['click','erase']);
  assert.equal(modeToolName('sam','diffuse'),'SAM 选物');
  assert.equal(modeToolName('manual','brush'),'手绘选区');
  assert.equal(modeToolName('prompt','brush'),'涂鸦提示');
});

test('switching levels returns to the chosen assisted method and remembered manual tool',()=>{
  const ui=workbench({mode:'superpixels'});
  ui.chooseLevel('L0');assert.equal(ui.state.tab,'manual');assert.equal(ui.state.tool,'polygon');
  assert.equal(ui.state.selectedKey,null);assert.equal(ui.state.lastGestureRef,null);
  assert.equal(ui.state.reviewOpen,false);
  ui.chooseTool('brush');ui.chooseLevel('L1');
  assert.equal(ui.state.tab,'superpixels');assert.equal(ui.state.tool,'click');
  ui.chooseLevel('L0');assert.equal(ui.state.tool,'brush');
});

test('L2 uses independent automatic candidates and preserves L1 method selection',()=>{
  const ui=workbench({mode:'superpixels'});
  ui.chooseLevel('L2');assert.equal(ui.state.level,'L2');assert.equal(ui.state.tab,'automatic');
  assert.deepEqual(modeTools('automatic'),[]);
  const before=ui.state;
  ui.chooseTool('polygon');ui.chooseTool('erase');assert.deepEqual(ui.state,before);
  ui.chooseLevel('L1');assert.equal(ui.state.tab,'superpixels');
});

test('SAM tool and shortcuts cannot jump into an unrelated algorithm',()=>{
  const ui=workbench();ui.chooseTool('diffuse');
  assert.equal(ui.state.tab,'sam');assert.equal(ui.state.tool,'diffuse');
  ui.chooseTool('click');assert.equal(ui.state.tab,'sam');assert.equal(ui.state.tool,'diffuse');
  ui.chooseLevel('L0');ui.chooseTool('diffuse');
  assert.equal(ui.state.tab,'manual');assert.equal(ui.state.tool,'polygon');
  assert.equal(ui.messages.length,3); // Manual entry plus two unavailable-tool hints.
});

test('busy writes and unfinished regions prevent level and method switches',()=>{
  for(const options of [{busy:true},{unfinished:{polygon:[[1,1],[1,3],[3,3]]}}]){
    const ui=workbench(options),before=ui.state;
    ui.chooseLevel('L0');ui.chooseMethod('superpixels');
    assert.deepEqual(ui.state,before);
    if(options.unfinished)assert.match(ui.errors.join(' '),/确认或清除未确认选区/);
  }
});

test('manual mode hides all pending algorithm candidates; SAM only sees its current view',()=>{
  const expression=ts.transpileModule(`const result=${initializer('canvasWorking')};`,{
    compilerOptions:{target:ts.ScriptTarget.ES2022,module:ts.ModuleKind.None}}).outputText;
  const project=new Function('working','tab','samView',`${expression};return result;`);
  const confirmed={png_base64:'same-authoritative-overlay'};
  const working={overlay:confirmed,queue:[{method:'sam',view_ref:'current'}, {method:'sam',view_ref:'old'}, {method:'diffusion'}]};
  assert.deepEqual(project(working,'manual',{view_ref:'current'}).queue,[]);
  assert.deepEqual(project(working,'automatic',{view_ref:'current'}).queue,[]);
  assert.equal(project(working,'manual',null).overlay,confirmed);
  assert.deepEqual(project(working,'sam',{view_ref:'current'}).queue,[working.queue[0]]);
  assert.deepEqual(project(working,'superpixels',null).queue,[working.queue[2]]);
  assert.equal(working.queue.length,3); // Switching groups never discards persisted candidates.
});

test('real level selector enables L0/L1/L2 and explicitly disables future levels',()=>{
  const compiled=ts.transpileModule(readFileSync(new URL('../src/components/annotation/AnnotationLevels.tsx',import.meta.url),'utf8'),{
    compilerOptions:{target:ts.ScriptTarget.ES2022,module:ts.ModuleKind.CommonJS,jsx:ts.JsxEmit.React}}).outputText;
  const exports={};new Function('React','require','exports',compiled)(React,()=>({LEVELS}),exports);
  const selected=[];
  const tree=exports.default({value:'L0',disabled:false,onChange:value=>selected.push(value)});
  const buttons=tree.props.children;
  assert.equal(buttons[0].props['aria-pressed'],true);
  for(const button of buttons)button.props.onClick();
  assert.deepEqual(selected,['L0','L1','L2']);
  assert.equal(buttons.filter(button=>button.props.disabled).length,2);
  const html=renderToStaticMarkup(tree);
  assert.match(html,/标注等级/);assert.equal((html.match(/<small>未开放<\/small>/g)||[]).length,2);
});
