import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import test from 'node:test';
import React from 'react';
import {renderToStaticMarkup} from 'react-dom/server';
import ts from 'typescript';
import {edgeTrimRadius} from '../src/components/annotation/samEdgeTrim.ts';
import {displayRequest} from '../src/components/annotation/display/display.ts';

// Execute the production callbacks, including its failure and selection handling.
const source=ts.createSourceFile('AnnotationWorkbench.tsx',readFileSync(new URL(
  '../src/components/annotation/AnnotationWorkbench.tsx',import.meta.url),'utf8'),ts.ScriptTarget.Latest,true,ts.ScriptKind.TSX);
function callback(name){
  let result;
  function visit(node){
    if(ts.isVariableDeclaration(node)&&node.name.getText(source)===name)result=node.initializer.getText(source);
    else ts.forEachChild(node,visit);
  }
  visit(source);assert.ok(result);return result;
}
test('manual RGB starts on the automatic SAM view until a channel changes',()=>{
  const mode=new Function('activeMode','displayRgb',`return ${callback('previewMode')}`);
  const preview=(selected,rgb)=>displayRequest(mode(selected,rgb),7,rgb,'auto',448);
  assert.deepEqual(preview('rgb'),preview('auto'));
  assert.equal(preview('rgb',[354,217,90]).bands,'354,217,90');
  assert.equal(preview('auto',[354,217,90]).bands,'auto');
  assert.equal(preview('single').band,7);
});

const actual=ts.transpileModule(`const changeEdgeTrim=${callback('changeEdgeTrim')}; const edit=${callback('edit')};`,{
  compilerOptions:{target:ts.ScriptTarget.ES2022,module:ts.ModuleKind.None}}).outputText;
function workbench({candidate={candidate_ref:'old',revision:4,pixel_count:24},failure=false,busy=false}={}){
  return new Function('edgeTrimRadius','samSelected','failure','busy',`
    const id='cube',ready=true,draftRevision=4,geometry=null,selectedId='label',busyRef={current:busy};
    const requests=[],errors=[];let preferences={enabled:true,radius:1},selected='old';
    const setError=value=>errors.push(value),setEdgeTrim=value=>{preferences=value;},setSelectedKey=value=>{selected=value;};
    const api={samTrim:async(id,body)=>{requests.push({id,body});return {candidate_ref:'replacement'};},
      samAccept:async()=>{requests.push('accept');}};
    const execute=async(operation,message,metadata,afterRead)=>{
      if(failure)return false;await operation();selected='first-alternative';afterRead?.();return true;
    };
    ${actual}
    return {changeEdgeTrim,edit,requests,errors,get preferences(){return preferences;},get selected(){return selected;}};
  `)(edgeTrimRadius,candidate,failure,busy);
}

test('turning trim off replaces the selected alternative and remembers the last positive width',async()=>{
  const ui=workbench();
  await ui.changeEdgeTrim({enabled:false,radius:3});
  assert.deepEqual(ui.requests,[{id:'cube',body:{candidate_ref:'old',revision:4,radius:0}}]);
  assert.equal(ui.selected,'replacement');
  assert.deepEqual(ui.preferences,{enabled:false,radius:3});
});

test('trim settings without a candidate apply to the next prediction without writing annotations',async()=>{
  const ui=workbench({candidate:null});await ui.changeEdgeTrim({enabled:true,radius:2});
  assert.deepEqual(ui.requests,[]);assert.equal(ui.preferences.radius,2);
});

test('a failed candidate update or busy workbench cannot silently change remembered trim settings',async()=>{
  for(const options of [{failure:true},{busy:true}]){
    const ui=workbench(options);await ui.changeEdgeTrim({enabled:false,radius:2});
    assert.deepEqual(ui.preferences,{enabled:true,radius:1});assert.equal(ui.selected,'old');
  }
});

test('label clicks and Enter cannot submit a candidate emptied by trim',async()=>{
  const ui=workbench({candidate:{candidate_ref:'empty',revision:4,pixel_count:0}});
  assert.equal(await ui.edit('confirm'),false);
  assert.deepEqual(ui.requests,[]);assert.match(ui.errors[0],/关闭自动去边/);
});

test('production trim control shows exact retained pixels, original-outline legend and empty recovery',()=>{
  const compiled=ts.transpileModule(readFileSync(new URL('../src/components/annotation/SamEdgeTrim.tsx',import.meta.url),'utf8'),{
    compilerOptions:{target:ts.ScriptTarget.ES2022,module:ts.ModuleKind.CommonJS,jsx:ts.JsxEmit.React}}).outputText;
  const exports={};new Function('React','exports',compiled)(React,exports);
  const html=renderToStaticMarkup(React.createElement(exports.default,{value:{enabled:true,radius:2},disabled:false,onChange(){},
    candidate:{pixel_count:0,edge_trim:{radius:2,original_pixels:18,retained_pixels:0,removed_pixels:18}}}));
  assert.match(html,/自动去边/);assert.match(html,/保留 0 \/ 18 像素/);
  assert.match(html,/白线为原始轮廓/);assert.match(html,/减小宽度或关闭自动去边/);
  assert.match(html,/腐蚀后均值/);
});
