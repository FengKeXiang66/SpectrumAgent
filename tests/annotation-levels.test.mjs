import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import test from 'node:test';
import ts from 'typescript';
import React from 'react';
import * as tools from '../src/components/annotation/annotationLevels.ts';
import {modeTools, modeToolName} from '../src/components/annotation/annotationLevels.ts';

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
const actual=ts.transpileModule(['pendingSelection','activate','chooseTool','toggleAdjustment'].map(name=>'const '+name+'='+initializer(name)+';').join('\n'),{
  compilerOptions:{target:ts.ScriptTarget.ES2022,module:ts.ModuleKind.None}}).outputText;
function workbench({mode='automatic',busy=false,unfinished=null}={}){
  return new Function('modeTools','mode','busy','unfinished',`
    let tab=mode, availableTools=modeTools(mode), tool=modeTools(mode)[0]??'diffuse';
    const busyRef={current:busy},draft=unfinished,selectingBand=false;
  let editingRegions=false,adjusting=mode!=='automatic',inReview=false;
  const setEditingRegions=value=>{editingRegions=value;};
    let prompt='point',reviewOpen=true,inspection='point',selectedKey='old-candidate',lastGestureRef='old-gesture';const errors=[];
    const setTab=value=>{tab=value;availableTools=modeTools(value);};
    const setInspection=value=>{inspection=value;};
    const setTool=value=>{tool=value;},setPrompt=value=>{prompt=value;},setReviewOpen=value=>{reviewOpen=value;};
    const setSelectedKey=value=>{selectedKey=value;},setLastGestureRef=value=>{lastGestureRef=value;};
    const setError=value=>errors.push(value),setMessage=()=>{};
    ${actual}
    return {activate,chooseTool,errors,
      toggle(ready){adjusting=tab!=='automatic'||editingRegions;inReview=ready;toggleAdjustment();},
      get open(){return tab!=='automatic'||editingRegions;},
      get state(){return {tab,tool,prompt,reviewOpen,inspection,selectedKey,lastGestureRef};}};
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

test('workbench opens on automation and shows tools rather than levels',()=>{
  const normal=source.text;
  assert.match(normal,/initialMethod = 'automatic'/);
  assert.doesNotMatch(normal,/AnnotationLevels|未开放|切换等级|半自动标注/);
  assert.match(normal,/aria-label="画布工具"/);
  assert.match(normal,/aria-label="下一张"/);
  assert.match(normal,/返回核查/);
  assert.match(normal,/\{adjusting && <>\s*<CanvasTools/);
  assert.match(normal,/aria-expanded=\{adjusting\}/);
});

test('review stays automatic until adjustment, including blank images and guarded exits',()=>{
  const ui=workbench();
  assert.equal(ui.open,false);
  ui.toggle(true); assert.equal(ui.open,true); assert.equal(ui.state.tab,'automatic');
  ui.toggle(true); assert.equal(ui.open,false);
  ui.toggle(false); assert.equal(ui.open,true); assert.equal(ui.state.tool,'polygon');
  ui.chooseTool('brush'); ui.toggle(false); assert.equal(ui.open,false);
  assert.equal(ui.state.tab,'automatic');
  const incomplete=workbench({mode:'manual',unfinished:{polygon:[[1,1],[3,3],[3,1]]}});
  incomplete.toggle(false); assert.equal(incomplete.open,true);
  assert.match(incomplete.errors.join(' '),/确认或取消未确认选区/);
});

test('direct switching leaves inspection and clears transient selections',()=>{
  const ui=workbench();
  ui.activate('manual','polygon');
  assert.equal(ui.state.tab,'manual');assert.equal(ui.state.tool,'polygon');
  assert.equal(ui.state.selectedKey,null);assert.equal(ui.state.lastGestureRef,null);
  assert.equal(ui.state.reviewOpen,false);assert.equal(ui.state.inspection,'edit');
  ui.activate('superpixels');assert.equal(ui.state.tool,'click');
  ui.activate('sam');assert.equal(ui.state.tool,'diffuse');
  ui.activate('automatic');assert.equal(ui.state.tab,'automatic');
  assert.deepEqual(modeTools('automatic'),[]);
});

test('shortcuts activate the matching tool directly and preserve prompt drawing',()=>{
  const ui=workbench();
  ui.chooseTool('polygon');assert.equal(ui.state.tab,'manual');
  ui.chooseTool('click');assert.equal(ui.state.tab,'superpixels');
  ui.chooseTool('brush');assert.equal(ui.state.tool,'brush');assert.equal(ui.state.tab,'manual');
  ui.activate('prompt');assert.equal(ui.state.prompt,'box');
  ui.chooseTool('brush');assert.equal(ui.state.prompt,'doodle');assert.equal(ui.state.tab,'prompt');
  ui.activate('sam');ui.chooseTool('diffuse');assert.equal(ui.state.tab,'sam');
});

test('busy writes and unfinished regions block tool switches including shortcuts',()=>{
  for(const options of [{busy:true},{unfinished:{polygon:[[1,1],[1,3],[3,3]]}}]){
    const ui=workbench(options),before=ui.state;
    ui.activate('manual','polygon');ui.activate('superpixels');ui.chooseTool('erase');
    assert.deepEqual(ui.state,before);
    if(options.unfinished)assert.match(ui.errors.join(' '),/确认或取消未确认选区/);
  }
});

test('manual mode hides all pending algorithm candidates; SAM only sees its current view',()=>{
  const expression=ts.transpileModule(`const result=${initializer('canvasWorking')};`,{
    compilerOptions:{target:ts.ScriptTarget.ES2022,module:ts.ModuleKind.None}}).outputText;
  const project=new Function('working','tab','samView',`const useMemo=compute=>compute();${expression};return result;`);
  const confirmed={png_base64:'same-authoritative-overlay'};
  const working={overlay:confirmed,queue:[{method:'sam',view_ref:'current'}, {method:'sam',view_ref:'old'}, {method:'diffusion'}]};
  assert.deepEqual(project(working,'manual',{view_ref:'current'}).queue,[]);
  assert.deepEqual(project(working,'automatic',{view_ref:'current'}).queue,[]);
  assert.equal(project(working,'manual',null).overlay,confirmed);
  assert.deepEqual(project(working,'sam',{view_ref:'current'}).queue,[working.queue[0]]);
  assert.deepEqual(project(working,'superpixels',null).queue,[working.queue[2]]);
  assert.equal(working.queue.length,3); // Switching groups never discards persisted candidates.
});

test('adjustment toolbar provides editing and places specialist methods under more tools',()=>{
  const compiled=ts.transpileModule(readFileSync(new URL('../src/components/annotation/CanvasTools.tsx',import.meta.url),'utf8'),{
    compilerOptions:{target:ts.ScriptTarget.ES2022,module:ts.ModuleKind.CommonJS,jsx:ts.JsxEmit.React}}).outputText;
  const exports={};
  new Function('React','require','exports',compiled)(React,name=>name.includes('annotationLevels')?tools:{Icon:'svg',Popup:'details'},exports);
  const actions=[];
  const render=(disabled,showRegions=true)=>React.Children.toArray(exports.default({showRegions,mode:'automatic',tool:'diffuse',bindings:{},
    editing:true,disabled,activate:(...args)=>actions.push(args)}).props.children);
  const controls=render(false), direct=controls.filter(c=>c.type==='button');
  assert.equal(direct[0].props['aria-pressed'],true);
  assert.equal(direct[0].props.children.at(-1),'核对轮廓');
  assert.deepEqual(render(false,false).filter(c=>c.type==='button').map(c=>c.props.children.at(-1)),['点选','多边形','手绘','橡皮']);
  direct.forEach(c=>c.props.onClick());
  assert.deepEqual(actions,[['automatic'],['sam'],['manual','polygon'],['manual','brush'],['manual','erase']]);
  const more=controls.find(c=>c.type==='details');
  assert.equal(more.props.title,'更多工具');
  assert.deepEqual(more.props.children.map(c=>c.props.children),['超像素','光谱扩散','扩散提示']);
  assert.ok(render(true).filter(c=>c.type==='button').every(c=>c.props.disabled));
});
