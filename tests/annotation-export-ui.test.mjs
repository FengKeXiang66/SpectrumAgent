import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import test from 'node:test';
import React from 'react';
import { renderToStaticMarkup } from 'react-dom/server';
import ts from 'typescript';

// Execute the workbench's actual callbacks and render its actual hint/disabled
// expressions. The harness supplies state setters and async API boundaries;
// it does not maintain a second implementation of the save/export behavior.
const source=ts.createSourceFile('AnnotationWorkbench.tsx',readFileSync(
  new URL('../src/components/annotation/AnnotationWorkbench.tsx',import.meta.url),'utf8'),
  ts.ScriptTarget.Latest,true,ts.ScriptKind.TSX);
function find(predicate){
  let found;
  function visit(node){if(found)return;if(predicate(node))found=node;else ts.forEachChild(node,visit);}
  visit(source);assert.ok(found,'Workbench callback/control not found');return found;
}
const callback=name=>find(node=>ts.isVariableDeclaration(node)&&node.name.getText(source)===name).initializer.getText(source);
const element=text=>find(node=>ts.isJsxElement(node)&&node.children.some(
  child=>ts.isJsxText(child)&&child.text.includes(text)));
const exportButton=element('导出上次已保存标注');
const disabled=exportButton.openingElement.attributes.properties.find(attr=>attr.name?.text==='disabled').initializer.expression;
const hint=element('将导出上次保存的快照').parent;
const actual=ts.transpileModule(`
  const pendingSelection=${callback('pendingSelection')};
  const save=${callback('save')};
  const cancelSave=${callback('cancelSave')};
  const completeSave=${callback('completeSave')};
  const undo=${callback('undo')};
  const exportData=${callback('exportData')};
  function exportDisabled(){return (${disabled.getText(source)});}
  function snapshotHint(){return (${hint.getText(source)});}
`,{compilerOptions:{target:ts.ScriptTarget.ES2022,module:ts.ModuleKind.None,jsx:ts.JsxEmit.React}}).outputText;

function workbench({failSave=false}={}){
  const factory=new Function('React','failSave',`
    let hasSaved=false,busy=false,exportStale=true,path='',readOnly=false;
    let intent=null;
    const loadTicket={current:1},setResume=()=>{},busyRef={current:false},setIntent=v=>{intent=v},setReviewEpoch=()=>{};
    const awaitingReview=false,canAutoFinalize=false,draft=null,selectingBand=false,onSaved=undefined;
    const canNavigate=()=>false; // This fixture contains a single image.
    const events=[],errors=[],id='cube',hasLabels=true,ready=true,note='',exportFormat='npz';
    const alive={current:true},postSave={current:null};
    const setHasSaved=value=>{hasSaved=value;};
    const setExportStale=value=>{exportStale=value;};
    const setDataExportPath=value=>{path=value;};
    const setError=value=>errors.push(value),setQuality=()=>{},setExportResult=()=>{},setDraft=()=>{};
    const api={
      save:async()=>{events.push('save');if(failSave)throw new Error('Save failed');
        return {quality:null,export:{ok:true,path:null,error:null}};},
      undo:async()=>{events.push('undo');},
      export:async()=>{events.push('export');return {path:'/project/data.npz'};},
    };
    const execute=async(operation,success,metadata=false)=>{
      busy=true;
      try{
        await operation();
        // A stale current-list response can follow an acknowledged first save.
        if(metadata)setHasSaved(false);
        return true;
      }catch{return false;}finally{busy=false;}
    };
    ${actual}
    const confirm=async()=>{
      if(!await save())return false;
      let saved;
      try{saved=await api.save();}catch(error){if(!failSave)throw error;return false;}
      await completeSave([{cube_id:id,saved}],true);
      return true;
    };
    return {save:confirm,undo,exportData,exportDisabled,snapshotHint,events,errors,
      get hasSaved(){return hasSaved;},get path(){return path;}};
  `);
  return factory(React,failSave);
}

test('first successful save immediately enables export despite a stale current listing',async()=>{
  const ui=workbench();
  assert.equal(ui.exportDisabled(),true);
  assert.equal(await ui.save(),true);
  assert.equal(ui.hasSaved,true);
  assert.equal(ui.exportDisabled(),false);
});

test('failed first save leaves export unavailable',async()=>{
  const ui=workbench({failSave:true});
  assert.equal(await ui.save(),false);
  assert.equal(ui.hasSaved,false);
  assert.equal(ui.exportDisabled(),true);
});

test('unsaved edits show the saved-snapshot hint and export never calls save implicitly',async()=>{
  const ui=workbench();
  assert.equal(await ui.save(),true);
  assert.equal(renderToStaticMarkup(ui.snapshotHint()),'');
  await ui.undo();
  assert.match(renderToStaticMarkup(ui.snapshotHint()),/将导出上次保存的快照.*未保存的修改不会包含/);
  await ui.exportData();
  assert.deepEqual(ui.events,['save','undo','export']);
  assert.equal(ui.exportDisabled(),false);
  assert.equal(ui.path,'/project/data.npz');
});
