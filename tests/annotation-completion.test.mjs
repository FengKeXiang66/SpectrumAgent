import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import test from 'node:test';
import React from 'react';
import { renderToStaticMarkup } from 'react-dom/server';
import ts from 'typescript';
import { pendingImages } from '../src/components/annotation/pending.ts';
import { recordsInOrder } from '../src/components/datasets/selection.ts';

const source=ts.createSourceFile('workbench.tsx',readFileSync(new URL('../src/components/annotation/AnnotationWorkbench.tsx',import.meta.url),'utf8'),ts.ScriptTarget.Latest,true,ts.ScriptKind.TSX);
function find(file,predicate){let found;function visit(n){if(!found&&predicate(n))found=n;else if(!found)ts.forEachChild(n,visit);}visit(file);assert.ok(found);return found;}
const initializer=name=>find(source,n=>ts.isVariableDeclaration(n)&&n.name.getText(source)===name).initializer.getText(source);
const nav=find(source,n=>ts.isJsxElement(n)&&n.openingElement.tagName.getText(source)==='nav'&&n.openingElement.attributes.getText(source).includes('切换数据集'));
const app=ts.createSourceFile('App.tsx',readFileSync(new URL('../src/App.tsx',import.meta.url),'utf8'),ts.ScriptTarget.Latest,true,ts.ScriptKind.TSX);
const returnCallback=find(app,n=>ts.isJsxAttribute(n)&&n.name.getText(app)==='onReturnToAssistant').initializer.expression.getText(app);
const production=ts.transpileModule(`
  const taskRecords=${initializer('taskRecords')};
  const pendingSelection=${initializer('pendingSelection')};
  const reviewScope=${initializer('reviewScope')};
  const navigationRecords=${initializer('navigationRecords')};
  const imageOptions=${initializer('imageOptions')};
  const position=${initializer('position')};
  const pending=${initializer('pending')};
  const isLastImage=${initializer('isLastImage')};
  const canAutoFinalize=${initializer('canAutoFinalize')};
  const saveBlocked=${initializer('saveBlocked')};
  const quickSave=${initializer('quickSave')};
  const save=${initializer('save')};
  const cancelSave=${initializer('cancelSave')};
  const completeSave=${initializer('completeSave')};
  const canNavigate=${initializer('canNavigate')};
  const saveAndNavigate=${initializer('saveAndNavigate')};
  const finishAnnotation=${initializer('finishAnnotation')};
  const onReturnToAssistant=${returnCallback};
  const renderNavigation=()=>(${nav.getText(source)});
`,{compilerOptions:{target:ts.ScriptTarget.ES2022,module:ts.ModuleKind.None,jsx:ts.JsxEmit.React}}).outputText;

function workbench(options={}){
  return new Function('React','options','pendingImages','recordsInOrder',`
    const useMemo=compute=>compute();
    let intent=null;
    const loadTicket={current:1},setResume=value=>{options.resume=value},setIntent=value=>{intent=value},setReviewEpoch=()=>{},datasetScopeCurrent=()=>true;
    const onSaved=options.onSaved;
    const records=[{id:'first',display_name:'第一张',workflow_status:options.firstStatus},{id:'last',display_name:'最后一张'}];
    const id=options.id??'last',record=records.find(r=>r.id===id),batch=options.batch;
    const reviewQueue=options.reviewQueue;
    let busy=!!options.busy,ready=options.ready??true,synchronized=true;
    const awaitingReview=!!options.awaitingReview;
    const inReview=!!options.auto,autoState={cube:id,jobRef:'job',revision:0,pending:2,...options.auto};
    const batchRef=undefined,setBusy=value=>{busy=value},describeAnnotationError=String;
    const autoApi={decide:async(_,body)=>events.push(body.action)};
    const publication={summary:async()=>({items:[{cube_id:id}],operation:'ticket'}),
      submit:async()=>({results:[{cube_id:id,saved:await api.save()}]})};
    const hasLabels=options.hasLabels??true,draft=options.draft??null,note=options.note??'';
    const selectingBand=!!options.selectingBand,inlineReady=!!options.inline;
    const alive={current:true},busyRef={current:busy},postSave={current:null},events=[],errors=[];
    let release,screen='s05';
    const setScreen=value=>{events.push('assistant');screen=value;};
    const requests=[],failures=[];
    const sessionRef={current:{canSend:!options.chatBlocked,state:{pending:options.pending??null},
      sendBlockedReason:options.chatBlocked?'对话正在处理':null,
      dispatch:event=>failures.push(event),
      request:async(payload,settings)=>{events.push('preprocessing');requests.push({payload,settings});}}};
    const guardCallback={current:blocked=>events.push(blocked?'blocked':'released')};
    const displayName=r=>r.display_name;
    const onNavigate=target=>events.push('navigate:'+target.id),navigate=delta=>onNavigate(navigationRecords[position+delta]);
    const setError=value=>errors.push(value),setQuality=()=>{},setExportResult=()=>{},setExportStale=()=>{},setHasSaved=()=>{};
    const api={save:async()=>{
      events.push('save');
      if(options.defer)await new Promise(resolve=>{release=resolve;});
      if(options.fail)throw Error('Save failed');
      return {quality:null,export:{ok:!options.projectionFailure}};
    }};
    const execute=async operation=>{
      if(busyRef.current)return false;
      busyRef.current=true;busy=true;
      try{await operation();return !options.readFailure;}catch{return false;}
      finally{busyRef.current=false;busy=false;}
    };
    ${production}
    const confirm=async()=>{
      if(!intent&&!inlineReady)return;
      try{
        const saved=await api.save();
        await completeSave([{cube_id:id,saved}],saved.export.ok);
      }catch(error){errors.push(error);}
    };
    return {save,saveBlocked,confirm,cancelSave,finishAnnotation,saveAndNavigate,onReturnToAssistant,renderNavigation,events,errors,requests,failures,release:()=>release?.(),get screen(){return screen;}};
  `)(React,options,pendingImages,recordsInOrder);
}
const settle=()=>new Promise(resolve=>setImmediate(resolve));

test('last image shows one Finish action; earlier images keep Next and Save-and-next',()=>{
  const last=renderToStaticMarkup(workbench().renderNavigation());
  assert.match(last,/>保存本图并配置训练<\/button>/);assert.doesNotMatch(last,/下一张/);
  const pending=renderToStaticMarkup(workbench({firstStatus:'need_annotation'}).renderNavigation());
  assert.match(pending,/下一张待标注（另有 1 张）/);
  const earlier=renderToStaticMarkup(workbench({id:'first'}).renderNavigation());
  assert.match(source.text,/aria-label="下一张"[^>]*disabled=\{!canNavigate\(1\)\}/);
  assert.match(renderToStaticMarkup(workbench({id:'first',awaitingReview:true}).renderNavigation()),/disabled=""[^>]*>保存并下一张/);
  assert.match(earlier,/保存并下一张 →/);assert.doesNotMatch(earlier,/>保存本图并配置训练<\/button>/);
  // The last image is the end of the actual annotation scope, including a single ready image.
  const one=renderToStaticMarkup(workbench({id:'first',batch:{readyCubeIds:['first']}}).renderNavigation());
  assert.match(one,/>保存本图并配置训练<\/button>/);
  const filtered=workbench({id:'first',reviewQueue:{filtered:true,scope:['first']}});
  assert.match(renderToStaticMarkup(filtered.renderNavigation()),/>保存本图并配置训练<\/button>/);
});

test('canceling the summary never saves or navigates',async()=>{
  const ui=workbench();ui.finishAnnotation();ui.cancelSave();await ui.confirm();
  assert.deepEqual(ui.events,[]);assert.deepEqual(ui.requests,[]);
});

test('Finish saves once, waits for success and returns to the existing assistant screen',async()=>{
  const saved=[];
  const ui=workbench({defer:true,onSaved:id=>saved.push(id)});ui.finishAnnotation();ui.finishAnnotation();assert.deepEqual(ui.events,[]);void ui.confirm();
  assert.deepEqual(ui.events,['save']);assert.equal(ui.screen,'s05');
  ui.release();await settle();
  assert.deepEqual(saved,['last']);
  assert.deepEqual(ui.events,['save','released','assistant','preprocessing']);assert.equal(ui.screen,'s01');
  assert.deepEqual(ui.requests,[{payload:{ui_action:{kind:'annotation_complete',cube_ids:['last']}},settings:undefined}]);
});

test('Finish hands off the actual batch scope; ordinary return only opens the assistant',async()=>{
  const ui=workbench({id:'first',batch:{readyCubeIds:['first']}});
  ui.finishAnnotation();await ui.confirm();await settle();
  assert.deepEqual(ui.requests[0].payload.ui_action.cube_ids,['first']);
  const ordinary=workbench();ordinary.onReturnToAssistant();
  assert.equal(ordinary.screen,'s01');assert.deepEqual(ordinary.requests,[]);
});

test('a blocked or pending conversation keeps saved annotations and explains the handoff failure',async()=>{
  for(const options of [{chatBlocked:true},{pending:{kind:'confirmation'}}]){
    const ui=workbench(options);ui.finishAnnotation();await ui.confirm();await settle();
    assert.deepEqual(ui.events,['save','released','assistant']);assert.equal(ui.screen,'s01');
    assert.deepEqual(ui.requests,[]);assert.equal(ui.failures[0].type,'failed');
    assert.match(ui.failures[0].detail,/标注已保存/);
  }
});

test('failed save, failed readback or failed JSON projection stays on the last image',async()=>{
  for(const options of [{fail:true},{readFailure:true},{projectionFailure:true}]){
    const ui=workbench(options);ui.finishAnnotation();await ui.confirm();await settle();
    assert.deepEqual(ui.events,['save']);assert.equal(ui.screen,'s05');
  }
});

test('earlier images still save and move forward without returning to the assistant',async()=>{
  const ui=workbench({id:'first'});ui.saveAndNavigate();assert.deepEqual(ui.events,[]);await ui.confirm();await settle();
  assert.deepEqual(ui.events,['save','released','navigate:last']);assert.equal(ui.screen,'s05');
});

test('quick save needs no prior acceptance and advances only after readback when requested',async()=>{
  for(const hasLabels of [false,true]){
    const ui=workbench({id:'first',auto:{},hasLabels});
    assert.equal(ui.saveBlocked,false);
    ui.saveAndNavigate();await settle();
    assert.deepEqual(ui.events,['finalize','save','released','navigate:last']);
  }
  const single=workbench({id:'first',auto:{},hasLabels:false});
  await single.save();
  assert.deepEqual(single.events,['finalize','save']);
  for(const auto of [{pending:0},{cube:'other'},{saved:true},{pending:0,checked:true}]){
    assert.equal(workbench({id:'first',auto,hasLabels:false}).saveBlocked,true);
  }
  const failed=workbench({id:'first',auto:{},hasLabels:false,projectionFailure:true});
  failed.saveAndNavigate();await settle();
  assert.deepEqual(failed.events,['finalize','save']);
});

test('an unacknowledged quick save keeps its exact operation and does not advance',async()=>{
  const options={id:'first',auto:{},fail:true};
  const ui=workbench(options);
  ui.saveAndNavigate();await settle();
  assert.equal(options.resume.operation,'ticket');
  assert.deepEqual(ui.events,['finalize','save']);
  assert.match(ui.errors.at(-1),/重查本次提交/);
});

test('inline save advances after successful readback only and stops at the last image',async()=>{
  const first=workbench({inline:true,id:'first',hasLabels:false});
  await first.confirm();
  assert.deepEqual(first.events,['save','released','navigate:last']);
  for(const options of [{id:'last'},{fail:true},{readFailure:true},{projectionFailure:true}]){
    const ui=workbench({inline:true,id:'first',...options});
    await ui.confirm();
    assert.deepEqual(ui.events,['save']);
  }
});

test('unfinished, busy, unread or unlabeled images cannot complete or create empty versions',async()=>{
  for(const options of [{draft:{polygon:[[1,1],[2,3],[3,1]]}},{busy:true},{ready:false},{hasLabels:false},{id:'first'}]){
    const ui=workbench(options);ui.finishAnnotation();await ui.confirm();await settle();
    assert.deepEqual(ui.events,[]);assert.equal(ui.screen,'s05');
  }
});

test('sidebar contains distribution information with no separate save action',()=>{
  const file='../src/components/annotation/CandidateQueue.tsx';
  const js=ts.transpileModule(readFileSync(new URL(file,import.meta.url),'utf8'),{fileName:file,compilerOptions:{target:ts.ScriptTarget.ES2022,module:ts.ModuleKind.CommonJS,jsx:ts.JsxEmit.React}}).outputText;
  const exports={};new Function('React','require','exports',js)(React,()=>({statistics:()=>null}),exports);
  const html=renderToStaticMarkup(React.createElement(exports.default,{working:null,labels:[],selectedKey:null,disabled:false,onSelect:()=>{},showCandidates:false}));
  assert.match(html,/已标注像素分布/);assert.doesNotMatch(html,/<button/);assert.doesNotMatch(html,/保存并聚合/);
});
