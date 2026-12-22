import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import test from 'node:test';
import React from 'react';
import ts from 'typescript';

function compile(file, require) {
  const source=ts.transpileModule(readFileSync(new URL(file,import.meta.url),'utf8'),{
    fileName:file,compilerOptions:{target:ts.ScriptTarget.ES2022,module:ts.ModuleKind.CommonJS,jsx:ts.JsxEmit.React}}).outputText;
  const exports={};new Function('React','require','exports',source)(React,require,exports);return exports;
}
const clientModule=compile('../src/components/annotation/auto-api.ts',()=>({invoke:()=>{throw Error('Unexpected native invoke');}}));

test('automatic IPC stays on fixed annotation operations, with explicit review revision',async()=>{
  const calls=[];const api=clientModule.autoClient(async(command,args)=>{calls.push({command,...args});return {};});
  await api.models('cube');await api.read('cube');await api.preview('cube','job','candidate');
  await api.review('cube',{job_ref:'job',candidate_ref:'candidate',revision:8,action:'accept',label_id:'label'});
  assert.ok(calls.every(c=>c.command==='annotations_forward'));
  assert.deepEqual(calls.map(c=>c.request.op),['auto_models','auto_read','auto_preview','auto_review']);
  assert.deepEqual(calls[1].request.body,{});assert.equal(calls[3].request.body.revision,8);
  assert.deepEqual(clientModule.defaultClassMapping({classes:[{id:'1',label_id:'p'},{id:'2',label_id:null}]}),{'1':'p'});
});

test('raising the candidate cap only refreshes the selected job and asks before recomputing edited regions',async()=>{
  const calls=[];
  const job={job_ref:'j',current_revision:5,status:'ready',expand_limit:512,has_review_edits:true,
    statistics:{at_limit:true,unprocessed:8,density:16},candidates:Array.from({length:128},(_,i)=>({
      candidate_ref:'c'+i,status:'pending',risk:'miss',pixel_count:16,recommendation:{label_id:null}}))};
  const api={read:async()=>structuredClone(job),preview:async()=>({}),decide:async(id,body)=>{
    calls.push({id,body});delete job.expand_limit;job.statistics.at_limit=false;job.statistics.expanded=true;
  }};
  const ui=panel({id:'cube',labels:[],api,view:null,reviewOnly:true,adjusting:false,
    onPreview:()=>{},onBusy:()=>{},onApplied:async()=>{}});
  const previous=globalThis.window;
  try {
    await ui.flush();
    assert.match(ui.text,/128 个候选上限.*512/);
    const button=ui.button('提高上限并重新生成');
    globalThis.window={confirm:()=>false};button.props.onClick();await ui.flush();
    assert.equal(calls.length,0);
    globalThis.window.confirm=()=>true;
    button.props.onClick();button.props.onClick();await ui.flush();
    assert.deepEqual(calls,[{id:'cube',body:{job_ref:'j',revision:5,action:'expand_limit'}}]);
    assert.doesNotMatch(ui.text,/提高上限并重新生成/);
  } finally {
    if(previous===undefined)delete globalThis.window;else globalThis.window=previous;
    ui.close();
  }
});

test('adjustment resumes the selected object on a later page and ignores unrelated jobs',async()=>{
  const candidates=Array.from({length:10},(_,i)=>({candidate_ref:'c'+i,status:'pending',pixel_count:16,
    focus_bounds:[i,0,i+4,4],recommendation:{label_id:null}}));
  for(const [jobRef,expected] of [['same',9],['other',0]]){
    let state;
    const api={models:async()=>({items:[]}),read:async()=>({job_ref:'same',status:'ready',candidates}),preview:async()=>({})};
    const ui=panel({id:'cube',labels:[],api,view:null,reviewOnly:true,adjusting:true,resume:{cube:'cube',jobRef,focusRef:'c9'},
      onPreview:()=>{},onBusy:()=>{},onApplied:async()=>{},onState:v=>state=v});
    try {
      await ui.flush();assert.equal(state.focusRef,'c'+expected);
      assert.deepEqual(state.focusBounds,candidates[expected].focus_bounds);
      ui.button('整图回看').props.onClick();await ui.flush();
      assert.ok(state.overview);assert.equal(state.focusRef,undefined);
    } finally {ui.close();}
  }
});

test('adjustment brings late risks to page one, keeps IDs and advances to the next issue',async()=>{
  let state,controller;
  const reviews=[],pages=[];
  const candidates=Array.from({length:19},(_,i)=>({candidate_ref:'c'+i,status:'pending',pixel_count:20,
    risk:'normal',draft_label_id:'pe',recommendation:{label_id:'pe'}}));
  Object.assign(candidates[0],{draft_label_id:null,risk:'miss'});
  Object.assign(candidates[8],{draft_label_id:null,angle_skipped:true,risk:'unknown'});
  Object.assign(candidates[16],{draft_label_id:null,risk:'background'});
  Object.assign(candidates[17],{draft_label_id:null,folder:{conflict:true}});
  Object.assign(candidates[18],{draft_label_id:null,risk:'segmentation'});
  const api={read:async()=>({status:'ready',job_ref:'j',candidates:structuredClone(candidates)}),
    preview:async(_,__,___,guide,refs)=>{
      if(refs.length)pages.push(refs);
      return {images:Object.fromEntries(refs.map(r=>[r,'png']))};
    },
    pick:async()=>({candidate_ref:'c7'}),
    review:async(_,body)=>{reviews.push(body);candidates.find(c=>c.candidate_ref===body.candidate_ref).status=body.action;}};
  const ui=panel({id:'cube',labels:[{id:'pe',name:'PE'}],api,view:null,reviewOnly:true,adjusting:false,
    onState:v=>state=v,onController:v=>controller=v,onPreview:()=>{},onBusy:()=>{},onApplied:async()=>{}});
  try {
    await ui.flush();ui.update({adjusting:true});await ui.flush();
    assert.deepEqual(pages.at(-1),['c16','c17','c18','c0','c1','c2','c3','c4']);
    assert.equal(state.focusRef,'c16');
    assert.match(ui.text,/#17 .*#18 .*#19 .*#1 /);
    ui.button('后一页').props.onClick();await ui.flush();
    ui.button('前一页').props.onClick();await ui.flush();
    assert.deepEqual(pages.map(page=>page.length),[8,8]);
    ui.button('非目标').props.onClick();await ui.flush();
    assert.equal(reviews[0].candidate_ref,'c16');
    assert.equal(state.focusRef,'c17');
    controller.pick([3,4]);await ui.flush();
    assert.equal(state.focusRef,'c7');assert.match(ui.text,/2 \/ 3/);
    ui.update({adjusting:false});await ui.flush();
    ui.update({adjusting:true});await ui.flush();
    assert.equal(state.focusRef,'c17');assert.match(ui.text,/1 \/ 3/);
    assert.equal(reviews.length,1);
  } finally {ui.close();}
});

test('one-click adoption only includes the current page and respects a manual subset',async()=>{
  const decisions=[];
  const current={status:'ready',current_revision:3,job_ref:'job',reference_id:'samples',
    candidates:Array.from({length:16},(_,i)=>({candidate_ref:'c'+i,status:'pending',risk:i===15?'unknown':'normal',
      batch_allowed:i!==15,pixel_count:20,recommendation:{reason:'样本',label_id:'pe'}}))};
  const api={models:async()=>({items:[]}),read:async()=>structuredClone(current),
    preview:async()=>({png_base64:'png'}),decide:async(_,body)=>decisions.push(body)};
  const ui=panel({id:'cube',labels:[{id:'pe',name:'PE'}],view:null,disabled:false,
    blocked:false,reviewOnly:true,api,onPreview:()=>{},onBusy:()=>{},onApplied:async()=>{}});
  try{
    await ui.flush();
    assert.doesNotMatch(ui.text,/采纳本页/);
    ui.button('后一页').props.onClick();await ui.flush();
    ui.button('采纳本页 8 项到草稿').props.onClick();await ui.flush();
    assert.deepEqual(decisions[0].candidates,current.candidates.slice(7,15).map(r=>r.candidate_ref));
    assert.equal(decisions[0].reference_id,'samples');
    ui.nodes.find(n=>n.props?.['aria-label']==='勾选区域 9').props.onChange({target:{checked:true}});
    await ui.flush();
    assert.doesNotMatch(ui.text,/采纳本页/);
    ui.button('采纳所选 1 项到草稿').props.onClick();await ui.flush();
    assert.deepEqual(decisions[1].candidates,['c8']);
    ui.button('前一页').props.onClick();await ui.flush();
    assert.doesNotMatch(ui.text,/采纳本页/);
  }finally{ui.close();}
});

// Run the actual component effects and handlers with deterministic hook state.
function panel(props, revision=42, publication=null, folders=null){
  const slots=[],effects=[],pending=[];let at=0,dirty=true,tree;
  const hooks={
    useState(initial){const i=at++;if(!(i in slots))slots[i]=typeof initial==='function'?initial():initial;
      return [slots[i],value=>{const next=typeof value==='function'?value(slots[i]):value;if(!Object.is(next,slots[i])){slots[i]=next;dirty=true;}}];},
    useRef(initial){const i=at++;return slots[i]??(slots[i]={current:initial});},
    useEffect(fn,deps){const i=at++,previous=slots[i];if(!previous||deps.some((d,j)=>!Object.is(d,previous.deps[j]))){
      pending.push(()=>{previous?.cleanup?.();slots[i]={deps,cleanup:fn()};});}}
  };
  const component=compile(folders?'../src/components/datasets/FolderLabels.tsx':publication?'../src/components/annotation/SaveDialog.tsx':'../src/components/annotation/AutomaticPanel.tsx',name=>name==='react'?hooks:
    name==='../annotation/api.ts'?{annotations:folders}:name==='./api.ts'?{publication}:name.includes('auto-api')?clientModule:name.includes('draft-api')?{drafts:{get:async()=>({revision})}}:
    {describeAnnotationError:e=>String(e)}).default;
  function nodes(node,result=[]){if(!node||typeof node!=='object')return result;
    if(Array.isArray(node)){node.forEach(n=>nodes(n,result));return result;}
    result.push(node);nodes(node.props?.children,result);return result;}
  const text=node=>typeof node==='string'||typeof node==='number'?String(node):Array.isArray(node)?node.map(text).join(''):node?.props?text(node.props.children):'';
  return {
    update(changes){Object.assign(props,changes);dirty=true;},
    async flush(){for(let n=0;n<30;n++){
      if(dirty){dirty=false;at=0;tree=component(props);
        if((publication&&!props.inline)||folders)tree.props.ref.current={showModal(){},close(){}};
        while(pending.length)pending.shift()();}
      await new Promise(resolve=>setImmediate(resolve));if(!dirty)return;
    }throw Error('Component effects did not settle');},
    button(label){const found=nodes(tree).find(n=>n.type==='button'&&text(n)===label);assert.ok(found,`Missing button: ${label}`);return found;},
    get nodes(){return nodes(tree);},
    get text(){return text(tree);},
    close(){for(const slot of slots)slot?.cleanup?.();}
  };
}

test('actual L2 panel generates without a model, previews, changes class and confirms one candidate',async()=>{
  let current={status:'empty',job_ref:null,candidates:[]};const reviews=[],starts=[],busy=[],previews=[];let applied=0;
  const candidates=[1,2].map(n=>({candidate_ref:`c${n}`,status:'pending',pixel_count:16,recommendation:{label_id:'pp',reason:'核对',agreement:.9}}));
  const api={models:async()=>({items:[]}),read:async()=>structuredClone(current),preview:async(_id,_job,candidate)=>({png_base64:candidate??'all'}),
    start:async(_id,body)=>{starts.push(body);current={status:'ready',job_ref:'job',candidates};return {job_ref:'job'};},
    review:async(_id,body)=>{reviews.push(body);current.candidates.find(c=>c.candidate_ref===body.candidate_ref).status='accepted';}};
  const ui=panel({id:'cube',labels:[{id:'pp',name:'PP'},{id:'pe',name:'PE'}],view:{bands:[0,1,2]},disabled:false,blocked:false,
    api,onPreview:v=>previews.push(v),onBusy:v=>busy.push(v),onApplied:async()=>{applied++;}});
  try {
    await ui.flush();assert.equal(ui.button('生成本图候选').props.disabled,false);
    ui.button('生成本图候选').props.onClick();await ui.flush();
    assert.equal(starts[0].revision,42);assert.equal(starts[0].model_id,null);assert.equal(starts[0].edge_trim_radius,1);
    assert.equal(reviews.length,0);assert.match(ui.text,/待核对 2 个/);
    ui.button('区域 1 · PP · 16 px').props.onClick();await ui.flush();
    const selector=ui.nodes.find(n=>n.type==='select'&&n.props.value==='pp');
    selector.props.onChange({target:{value:'pe'}});await ui.flush();
    ui.button('确认并下一个').props.onClick();await ui.flush();
    assert.equal(reviews.length,1);assert.equal(reviews[0].label_id,'pe');assert.equal(reviews[0].revision,42);
    assert.equal(applied,1);assert.match(ui.text,/待核对 1 个/);
    assert.equal(previews.at(-1).png_base64,'c2');assert.equal(busy.at(-1),false);
  } finally {ui.close();}
});

test('actual panel blocks generation while a hand-drawn region is unfinished',async()=>{
  const ui=panel({id:'cube',labels:[],view:{bands:[0,1,2]},disabled:false,blocked:true,
    api:{models:async()=>({items:[]}),read:async()=>({status:'empty',candidates:[]})},onPreview:()=>{},onBusy:()=>{},onApplied:async()=>{}});
  try {await ui.flush();assert.equal(ui.button('生成本图候选').props.disabled,true);assert.match(ui.text,/先确认或清除手工选区/);}
  finally {ui.close();}
});

test('workbench review-only panel leaves generation and progress in the shared toolbar',async()=>{
  const ui=panel({id:'cube',labels:[],view:{bands:[0,1,2]},disabled:false,blocked:false,reviewOnly:true,
    api:{models:async()=>({items:[]}),read:async()=>({status:'empty',candidates:[]})},onPreview:()=>{},onBusy:()=>{},onApplied:async()=>{}});
  try{await ui.flush();assert.ok(!ui.nodes.some(n=>n.type==='button'&&String(n.props.children).includes('生成')));
    assert.doesNotMatch(ui.text,/L[0-4]|顶部|提前生成|请选择标注方式/);assert.equal(ui.nodes.filter(n=>n.type==='progress').length,0);
  }finally{ui.close();}
});

test('L2 auto-selects a region, accepts sidebar labels, advances and picks on canvas without duplicate controls',async()=>{
  let controller;const reviews=[],picks=[];
  let current={status:'ready',job_ref:'job',candidates:[1,2,3].map(n=>({candidate_ref:`c${n}`,status:'pending',pixel_count:16,recommendation:{label_id:null}}))};
  const api={models:async()=>({items:[]}),read:async()=>structuredClone(current),preview:async()=>({png_base64:'all'}),
    pick:async(_id,_job,point)=>{picks.push(point);return {candidate_ref:'c3'};},
    review:async(_id,body)=>{reviews.push(body);current.candidates.find(c=>c.candidate_ref===body.candidate_ref).status=body.action==='accept'?'accepted':'rejected';}};
  const ui=panel({id:'cube',labels:[{id:'pe',name:'PE'},{id:'pp',name:'PP'}],view:null,disabled:false,blocked:false,reviewOnly:true,
    api,onPreview:()=>{},onBusy:()=>{},onApplied:async()=>{},onController:value=>{controller=value;}});
  try{
    await ui.flush();assert.ok(ui.button('待修边'));assert.ok(ui.button('稍后处理'));assert.ok(ui.button('非目标'));
    controller.accept('pe');await ui.flush();assert.equal(reviews[0].candidate_ref,'c1');assert.equal(reviews[0].label_id,'pe');
    controller.pick([3,7]);await ui.flush();assert.deepEqual(picks,[[3,7]]);
    controller.accept('pp');await ui.flush();assert.equal(reviews[1].candidate_ref,'c3');
    controller.reject();await ui.flush();assert.equal(reviews[2].candidate_ref,'c2');
    assert.match(ui.text,/本图候选已核对完成/);assert.ok(ui.button('整图已核查'));assert.match(ui.text,/修改已采纳类别/);assert.doesNotMatch(ui.text,/确认保存/);
  }finally{ui.close();}
});

test('production sidebar and number keys share the L2 confirmation handler',()=>{
  const file=ts.createSourceFile('workbench.tsx',readFileSync(new URL('../src/components/annotation/AnnotationWorkbench.tsx',import.meta.url),'utf8'),ts.ScriptTarget.Latest,true,ts.ScriptKind.TSX);
  let handler;function visit(n){if(ts.isVariableDeclaration(n)&&n.name.getText(file)==='selectLabel')handler=n.initializer.getText(file);else ts.forEachChild(n,visit);}visit(file);
  assert.ok(handler);
  const code=ts.transpileModule(`const selectLabel=${handler};`,{compilerOptions:{target:ts.ScriptTarget.ES2022,module:ts.ModuleKind.None}}).outputText;
  const accepted=[],manual=[];
  const execute=new Function('tab','autoReview','setSelectedId','samSelected','edit','busyRef','clickingRef',code+'return selectLabel;');
  execute('automatic',{current:{accept:id=>accepted.push(id)}},()=>{},false,()=>{throw Error('Wrong edit path');},{current:false},{current:false})('pe');
  execute('sam',{current:null},()=>{},true,(...args)=>manual.push(args),{current:false},{current:false})('pp');
  assert.deepEqual(accepted,['pe']);assert.deepEqual(manual,[['confirm',null,'pp']]);
});


test('inline batch accepts one scoped ticket without a second preview or automatic save',async()=>{
  const calls=[],saved=[];
  const ui=panel({id:'A',intent:'batch',inline:true,batchRef:'job',images:['A','B'].map(id=>({id,name:id})),
    note:'',complete:async()=>{}},0,{
    summary:async(...args)=>{
      calls.push(args);
      return {operation:'one',items:[{cube_id:'A',revision:2,regions:37,classes:{PP:37},ignored:[],issues:[]}]};
    },
    cancel:async()=>{},
    submit:async(_,value)=>{saved.push(value.items.map(r=>r.cube_id));return {results:[{cube_id:'A',saved:{export:{ok:true}}}]};}
  });
  try {
    await ui.flush();
    assert.deepEqual(calls,[['A',['A','B'],'',true,'job',true]]);
    assert.match(ui.text,/已跳过 1 张/);
    assert.deepEqual(saved,[]);
    ui.button('确认保存 1 张').props.onClick({detail:1});await ui.flush();
    assert.deepEqual(saved,[['A']]);
  } finally {ui.close();}
});

test('inline batch narrows the initial selection and confirms only with a new ticket',async()=>{
  const previews=[],submitted=[];
  const api={
    summary:async(_,ids)=>{
      previews.push(ids);
      return {operation:ids.length===1?'one':null,items:ids.map(cube_id=>({cube_id,revision:2,regions:37,
        classes:{PP:37},ignored:[],issues:cube_id==='A'?[]:['当前结果已保存']}))};
    },
    cancel:async()=>{},
    submit:async(_,summary)=>{submitted.push(summary.operation);return {results:[{cube_id:'A',saved:{export:{ok:true}}}]};}
  };
  const props={id:'A',intent:'batch',inline:true,images:['A','B','C'].map(id=>({id,name:id})),note:'',complete:async()=>{}};
  const ui=panel(props,0,api);
  try {
    await ui.flush();
    assert.deepEqual(previews,[['A','B','C'],['A']]);
    assert.deepEqual(submitted,[]);
    assert.match(ui.text,/已跳过 2 张/);
    ui.button('确认保存 1 张').props.onClick({detail:1});await ui.flush();
    assert.deepEqual(submitted,['one']);
  } finally {ui.close();}
  for(const extra of [{initialIds:['A','B']},{id:'B'}]){
    const manual=panel({...props,...extra},0,api);
    try {
      await manual.flush();
      assert.ok(manual.button('只选可保存的 1 张'));
      assert.doesNotMatch(manual.text,/已跳过/);
    } finally {manual.close();}
  }
});

test('batch summary revokes stale scope, ignores keyboard clicks, retries only failures',async()=>{
  const revoked=[],submitted=[],completed=[],previews=[];
  const api={
    summary:async(id,ids)=>{
      previews.push(ids);
      return {operation:ids.join(','),items:ids.map(cube_id=>({cube_id,filename:cube_id,issues:[],
        revision:5,regions:2,classes:{PP:2},ignored:[],uncertain:0,overwrite:cube_id==='B'}))};
    },
    cancel:async(id,op)=>revoked.push(op),
    submit:async(id,summary)=>{
      submitted.push(summary.operation);
      return {results:summary.items.map(({cube_id})=>cube_id==='B'&&submitted.length===1?
        {cube_id,error:'磁盘满'}:{cube_id,saved:{export:{ok:true}}})};
    }
  };
  const ui=panel({id:'A',intent:'batch',images:['A','B','C'].map(id=>({id,name:id})),note:'',
    cancel:()=>{},complete:async(rows,done)=>completed.push(done)},0,api);
  const check=async i=>{
    ui.nodes.filter(n=>n.type==='input')[i].props.onChange({target:{checked:true}});
    await ui.flush();
  };
  try{
    await ui.flush();
    assert.equal(ui.button('确认保存所选 0 张').props.disabled,true);
    await check(0);await check(1);
    assert.deepEqual(revoked,['A']);
    assert.match(ui.text,/新建 1 张 · 覆盖 1 张/);
    const click=ui.button('确认保存所选 2 张').props.onClick;
    click({detail:0});await ui.flush();assert.deepEqual(submitted,[]);
    click({detail:1});click({detail:2});await ui.flush();
    assert.deepEqual(submitted,['A,B']);assert.deepEqual(completed,[false]);
    assert.deepEqual(previews,[['A'],['A','B'],['B']]);
    assert.match(ui.text,/磁盘满/);
    ui.button('确认保存所选 1 张').props.onClick({detail:1});await ui.flush();
    assert.deepEqual(submitted,['A,B','B']);assert.deepEqual(completed,[false,true]);
  }finally{ui.close();}
});

test('an uncertain IPC receipt reuses the same operation',async()=>{
  const submitted=[];
  const ui=panel({id:'A',intent:'single',images:[{id:'A',name:'A'}],cancel:()=>{},complete:async()=>{}},0,{
    summary:async()=>({operation:'same',items:[{cube_id:'A',filename:'A',issues:[]}]}),
    cancel:async()=>{},submit:async(id,row)=>{submitted.push(row.operation);throw Error('timeout');}
  });
  try{
    await ui.flush();ui.button('确认保存本图').props.onClick({detail:1});await ui.flush();
    ui.button('重查本次提交').props.onClick({detail:1});await ui.flush();
    assert.deepEqual(submitted,['same','same']);
  }finally{ui.close();}
});


test('reviewOnly binds evidence, recommendation and filtered batch to visible candidates',async()=>{
  let controller;
  const decisions=[],reviews=[],renders=[];
  let current={status:'ready',current_revision:1, job_ref:'r',candidates:['pe','pp','pe'].map((id,i)=>({
    candidate_ref:'c'+i,status:'pending',risk:i===2?'background':'normal',batch_allowed:i!==2,pixel_count:20,
    recommendation:{reason:'核对证据',label_id:i===2?null:id,agreement:.9,valid_pixels:20,valid_fraction:1,
    ranking:[{label_id:id,votes:18},{label_id:id==='pe'?'pp':'pe',votes:2}]}}))};
  const api={models:async()=>({items:[]}),read:async()=>structuredClone(current),
    preview:async(_id,_job,candidate)=>({png_base64:candidate??'all'}),thumbnails:async()=>({images:{}}),
    spectra:async(_id,_job,ref)=>({candidate_ref:ref,mean:[1,2],surround:[2,1]}),
    pick:async(_,__,point)=>({candidate_ref:'c'+point[0]}),
    decide:async(_,body)=>decisions.push(body),review:async(_,body)=>{
      reviews.push(body);current.candidates.find(c=>c.candidate_ref===body.candidate_ref).status='accepted';
    }};
  const ui=panel({id:'cube',labels:[{id:'pe',name:'PE'},{id:'pp',name:'PP'}],view:null,disabled:false,
    blocked:false,reviewOnly:true,api,onPreview:v=>{if(v)renders.push(v.png_base64)},onBusy:()=>{},
    onApplied:async()=>{},onController:c=>controller=c});
  try{
    await ui.flush();
    assert.equal(renders.at(-1),'c2');
    controller.pick([0,0]);await ui.flush();
    assert.match(ui.text,/推荐 PE/);assert.match(ui.text,/备选 PP 2 票/);assert.match(ui.text,/不代表正确率/);
    assert.equal(ui.nodes.filter(n=>n.type==='input'&&n.props.type==='checkbox').length,2);
    ui.button('勾选本页正常推荐').props.onClick();await ui.flush();
    ui.nodes.find(n=>n.props?.['aria-label']==='按类别筛选').props.onChange({target:{value:'pp'}});await ui.flush();
    assert.equal(ui.button('采纳所选 0 项到草稿').props.disabled,true);
    ui.button('勾选本页正常推荐').props.onClick();await ui.flush();
    ui.button('采纳所选 1 项到草稿').props.onClick();await ui.flush();
    assert.deepEqual(decisions[0].candidates,['c1']);
    ui.nodes.find(n=>n.props?.['aria-label']==='按类别筛选').props.onChange({target:{value:''}});await ui.flush();
    controller.pick([0,0]);await ui.flush();
    ui.button('接受推荐 · PE').props.onClick();await ui.flush();
    assert.equal(reviews[0].choice,'recommendation');assert.equal(reviews[0].label_id,'pe');
    assert.equal(renders.at(-1),'c2');
    controller.pick([1,0]);await ui.flush();assert.equal(renders.at(-1),'c1');
    controller.accept('pe');await ui.flush();
    assert.equal(reviews[1].choice,'manual');assert.equal(reviews[1].label_id,'pe');
    assert.match(ui.text,/疑似背景/);
  } finally {ui.close();}
});

test('L2 curve and thumbnail requests keep the fixed preview route and selected IDs',async()=>{
  const calls=[];const api=clientModule.autoClient(async(_,args)=>calls.push(args.request));
  await api.spectra('one','job','current');await api.thumbnails('one','job',['one','two']);
  assert.deepEqual(calls.map(c=>c.op),['auto_preview','auto_preview']);
  assert.deepEqual(calls[0].body,{mode:'spectra',job_ref:'job',candidate_ref:'current'});
  assert.deepEqual(calls[1].body.candidates,['one','two']);
});

test('late curve for an earlier candidate cannot displace the selected spectrum',async()=>{
  let resolveFirst;
  const first=new Promise(resolve=>{resolveFirst=resolve});
  const current={status:'ready',current_revision:1,job_ref:'job',candidates:['pe','pp'].map(id=>({
    candidate_ref:id,status:'pending',risk:'normal',pixel_count:20,recommendation:{label_id:id,reason:'核对'}
  }))};
  const api={models:async()=>({items:[]}),read:async()=>current,preview:async()=>({}),
    spectra:async(_,__,id)=>id==='pe'?first:{candidate_ref:id,axis:[700,800],mean:[2,3],surround:[4,5]}};
  const ui=panel({id:'cube',labels:[{id:'pe',name:'PE'},{id:'pp',name:'PP'}],view:null,reviewOnly:true,
    disabled:false,blocked:false,api,onPreview:()=>{},onBusy:()=>{},onApplied:async()=>{}});
  const chart=()=>ui.nodes.find(n=>n.type?.name==='CurveChart').props.curves;
  try {
    await ui.flush();
    ui.nodes.find(n=>n.type==='details' && n.props.open===false).props.onToggle({currentTarget:{open:true}});
    await ui.flush();
    assert.equal(chart(),undefined);
    ui.nodes.find(n=>n.props?.['aria-label']==='按类别筛选').props.onChange({target:{value:'pp'}});
    await ui.flush();
    ui.nodes.find(n=>n.type==='details' && n.props.open===false).props.onToggle({currentTarget:{open:true}});
    await ui.flush();
    assert.equal(chart().candidate_ref,'pp');
    resolveFirst({candidate_ref:'pe',axis:[700,800],mean:[0,0],surround:[1,1]});
    await ui.flush();
    assert.equal(chart().candidate_ref,'pp');
    assert.match(ui.text,/推荐 PP/);
  } finally {ui.close();}
});

test('adjusting defers spectra until evidence opens and reuses previews only for this revision',async()=>{
  const current={status:'ready',current_revision:1,job_ref:'job',candidates:[{
    candidate_ref:'a',status:'pending',risk:'normal',pixel_count:20,recommendation:{label_id:null}
  }]};
  let curves=0,thumbs=0;
  const overlays=[];
  const api={read:async()=>({...current}),preview:async(_,__,ref,guide,refs)=>{
    overlays.push(ref);if(!refs.length)return {};
    assert.deepEqual(refs,['a']);thumbs++;return {images:{a:'img'}};},
    spectra:async()=>{curves++;return {candidate_ref:'a',axis:[700,800],mean:[1,2],surround:[3,4]};}};
  const ui=panel({id:'cube',labels:[],view:null,reviewOnly:true,adjusting:true,
    disabled:false,blocked:false,api,onPreview:()=>{},onBusy:()=>{},onApplied:async()=>{}});
  const toggle=async open=>{
    ui.nodes.find(n=>n.type==='details' && typeof n.props.open==='boolean').props.onToggle({currentTarget:{open}});
    await ui.flush();
  };
  try {
    await ui.flush();
    assert.deepEqual(overlays,['a']);
    assert.deepEqual([curves,thumbs],[0,1]);
    await toggle(true);await toggle(false);await toggle(true);
    assert.equal(curves,1);
    ui.update({adjusting:false});await ui.flush();
    ui.update({adjusting:true});await ui.flush();
    assert.deepEqual([curves,thumbs],[1,1]);
    current.current_revision++;
    ui.update({api:{...api}});await ui.flush();
    await toggle(true);
    assert.deepEqual([curves,thumbs],[2,2]);
  } finally {ui.close();}
});

test('workbench undo blocks old review actions until restored candidates arrive',async()=>{
  let resolve,controller,reads=0;
  const reviews=[];
  const job={status:'ready',current_revision:1,job_ref:'same',candidates:[
    {candidate_ref:'one',status:'pending',risk:'normal',pixel_count:20,recommendation:{label_id:'pe'}}]};
  const api={models:async()=>({items:[]}),read:async()=>++reads===2?new Promise(r=>{resolve=r}):job,
    preview:async()=>({}),review:async(_,body)=>reviews.push(body)};
  const ui=panel({id:'cube',labels:[{id:'pe',name:'PE'}],refreshVersion:'before',reviewOnly:true,
    disabled:false,blocked:false,api,onController:c=>controller=c,onPreview:()=>{},onBusy:()=>{},onApplied:async()=>{}});
  try {
    await ui.flush();
    assert.match(ui.text,/拆分区域/);
    ui.update({refreshVersion:'after'});
    await ui.flush();
    assert.doesNotMatch(ui.text,/拆分区域/);
    controller.accept('pe');await ui.flush();
    assert.equal(reviews.length,0);
    job.current_revision=2;
    resolve({...job});await ui.flush();
    ui.button('拆分区域').props.onClick();await ui.flush();
    ui.button('按切线拆分').props.onClick();await ui.flush();
    assert.equal(reviews[0].revision,2);
  } finally {ui.close();}
});

test('split requires a matching preview at the displayed revision and position',async()=>{
  const requests=[],reviews=[];
  const current={status:'ready',current_revision:17,job_ref:'same',candidates:[
    {candidate_ref:'one',status:'pending',risk:'unknown',pixel_count:16,recommendation:{label_id:null}}]};
  const api={models:async()=>({items:[]}),read:async()=>current,
    preview:async(_,__,___,guide)=>guide?new Promise(resolve=>requests.push({resolve,guide})): {},
    review:async(_,body)=>reviews.push(body)};
  const ui=panel({id:'cube',labels:[],view:null,reviewOnly:true,disabled:false,blocked:false,api,
    onPreview:()=>{},onBusy:()=>{},onApplied:async()=>{}});
  try {
    await ui.flush();
    ui.button('拆分区域').props.onClick();await ui.flush();
    assert.deepEqual(requests[0].guide,{axis:'x',position:50,revision:17});
    ui.nodes.find(n=>n.props?.['aria-label']==='切线位置').props.onChange({target:{value:'33'}});
    await ui.flush();
    requests[0].resolve({});await ui.flush();
    assert.equal(ui.button('按切线拆分').props.disabled,true);
    ui.button('按切线拆分').props.onClick();await ui.flush();
    assert.equal(reviews.length,0);
    requests[1].resolve({});await ui.flush();
    assert.equal(ui.button('按切线拆分').props.disabled,false);
    ui.button('按切线拆分').props.onClick();await ui.flush();
    assert.equal(reviews[0].position,33);assert.equal(reviews[0].revision,17);
  } finally {ui.close();}
});

test('folder IPC pins selected IDs, rule choices, preview receipt and rejects UI-only fields',async()=>{
  const {annotationClient}=compile('../src/components/annotation/api.ts',()=>({}));
  const posted=[];
  const api=annotationClient(async(command,{request})=>{assert.equal(command,'annotations_forward');posted.push(JSON.parse(JSON.stringify(request)));});
  const scope={project_id:'P',root:'R',cube_ids:['a','b'],depth:3,mode:'prefill',rules:[{directory:'批次A/PP',label_id:'id',same_class:true}]};
  await api.folderContext('P');
  await api.importTreePreview({...scope,all:true});
  await api.importTreeApply({...scope,preview_token:'bound',candidates:['x']});
  await api.folderUndo('P','batch');
  assert.deepEqual(posted.map(r=>r.op),['folder_context','import_tree_preview','import_tree_apply','folder_undo']);
  assert.deepEqual(posted[1].body,scope);
  assert.deepEqual(posted[2].body,{...scope,preview_token:'bound'});
  assert.deepEqual(posted[3].body,{project_id:'P',batch_id:'batch'});
});

test('compact automatic annotation needs only final save and keeps correction available',async()=>{
  let state;
  const candidate={candidate_ref:'c',status:'pending',pixel_count:16,folder:{label_id:'pe',token:'abc',name:'PE'},draft_label_id:'pe',recommendation:{label_id:null}};
  const api={models:async()=>({items:[]}),read:async()=>({status:'ready',job_ref:'job',current_revision:2,candidates:[candidate]}),preview:async()=>({})};
  const ui=panel({id:'cube',labels:[{id:'pe',name:'PE',color_hex:'#29807b'}],view:null,disabled:false,blocked:false,reviewOnly:true,
    api,adjusting:false,onPreview:()=>{},onBusy:()=>{},onApplied:async()=>{},onState:value=>{state=value;}});
  try{
    await ui.flush();
    assert.ok(state.canFinalize);assert.equal(state.prefilled,1);assert.equal(state.accepted,0);
    assert.match(ui.text,/本图已预填 1 个 · 已确认 0 个/);assert.match(ui.text,/无需逐个点标签/);assert.match(ui.text,/PE/);
    assert.doesNotMatch(ui.text,/目录待核查|接受目录预填|整图已核查|非目标|筛选与批量采纳|放弃本轮/);
    ui.update({adjusting:true});await ui.flush();
    assert.ok(ui.button('非目标'));
    ui.update({adjusting:false});await ui.flush();
    assert.doesNotMatch(ui.text,/非目标|筛选与批量采纳/);
  }finally{ui.close();}
});

test('whole image review hides edit controls and never selects or changes an unresolved candidate',async()=>{
  const previews=[], decisions=[];
  let controller;
  const job={status:'ready',job_ref:'job',current_revision:1,candidates:[
    {candidate_ref:'missing',status:'pending',pixel_count:16,risk:'unknown',recommendation:{label_id:null}}]};
  const api={models:async()=>({items:[]}),read:async()=>job,preview:async(_,ref,candidate)=>{
    previews.push(candidate);return {};
  },review:async(_,body)=>decisions.push(body)};
  const ui=panel({id:'cube',labels:[],view:null,reviewOnly:true,adjusting:false,disabled:false,blocked:false,api,
    onPreview:()=>{},onBusy:()=>{},onApplied:async()=>{},onController:value=>controller=value});
  try {
    await ui.flush();
    assert.match(ui.text,/1 个区域需要核对/);assert.doesNotMatch(ui.text,/非目标|筛选与批量采纳/);
    assert.ok(!controller);assert.deepEqual(previews,[undefined]);
    ui.update({adjusting:true});await ui.flush();
    assert.ok(ui.button('非目标'));assert.equal(previews.at(-1),'missing');
    ui.update({adjusting:false});await ui.flush();
    assert.ok(!controller);assert.equal(previews.at(-1),undefined);assert.deepEqual(decisions,[]);
  } finally {ui.close();}
});

test('folder labels appear directly without a separate acceptance or a review write',async()=>{
  const reviews=[];
  const folder={label_id:'pp',name:'PP',token:'bound',directory:'PP',reason:''};
  const candidate={candidate_ref:'c',status:'pending',pixel_count:16,folder,draft_label_id:'pp',recommendation:{label_id:null,reason:'无模型'}};
  const api={models:async()=>({items:[]}),read:async()=>({status:'ready',job_ref:'job',current_revision:12,candidates:[candidate],folder}),
    thumbnails:async()=>({images:{}}),spectra:async()=>({}),preview:async()=>({}),review:async(_,r)=>reviews.push(r)};
  const ui=panel({id:'cube',labels:[{id:'pp',name:'PP'}],view:{bands:[0,1,2]},disabled:false,blocked:false,reviewOnly:true,
    api,onPreview:()=>{},onBusy:()=>{},onApplied:async()=>{}});
  try {
    await ui.flush();
    assert.equal(reviews.length,0);
    assert.match(ui.text,/已预填/);
    assert.match(ui.text,/来自图片所在文件夹/);
    assert.doesNotMatch(ui.text,/区域 1 · 16 px · 未知类别|无模型/);
    assert.doesNotMatch(ui.text,/采纳所选/);
    assert.doesNotMatch(ui.text,/接受目录预填/);
    assert.deepEqual(reviews,[]);
  } finally {ui.close();}
});

test('folder preview is invalidated by scope, mode and mapping changes',async()=>{
  const posted=[];
  const mock={folderContext:async()=>({project_name:'测试',labels:[],roots:['R'],batches:[]}),
    importTreePreview:async request=>{posted.push(request);return {depth:1,matched:2,preview_token:'t',changes:[],skipped:[],
      candidates:[{directory:'PP',code:'L001',name:'PP',metadata:[],sample_count:2,prefill_allowed:true,same_class:request.rules.some(v=>v.same_class)}]};}};
  const ui=panel({project:'P',ids:['1','21'],scope:'跨页勾选'},42,null,mock);
  try {
    await ui.flush();
    assert.deepEqual(posted[0].cube_ids,['1','21']);
    assert.equal(posted[0].mode,'image');
    assert.equal(ui.button('应用到 2 张图片').props.disabled,false);
    ui.nodes.filter(n=>n.props.type==='radio')[1].props.onChange();
    await ui.flush();
    assert.equal(ui.button('应用到 2 张图片').props.disabled,true);
    ui.nodes.find(n=>n.props.type==='checkbox').props.onChange({target:{checked:true}});
    await ui.flush();
    ui.button('更新预览').props.onClick();await ui.flush();
    assert.deepEqual(posted[1].rules,[{directory:'PP',same_class:true}]);
    assert.equal(ui.button('应用到 2 张图片').props.disabled,false);
    ui.update({ids:[],scope:'全部'});await ui.flush();
    assert.equal(ui.button('应用到 2 张图片').props.disabled,true);
    assert.equal(posted.length,2);
  } finally {ui.close();}
});

test('mixed image keeps model evidence but disables folder and ordinary batch actions',async()=>{
  const folder={label_id:'pp',name:'PP',directory:'PP',conflict:true,reason:'图中已有与目录不同的前景类别，仅作提示，请逐项判断'};
  const candidate={candidate_ref:'c',status:'pending',pixel_count:16,folder,risk:'normal',batch_allowed:false,
    recommendation:{label_id:'pp',reason:'模型证据'}};
  const api={models:async()=>({items:[]}),read:async()=>({status:'ready',job_ref:'job',current_revision:12,candidates:[candidate],folder}),
    thumbnails:async()=>({images:{}}),spectra:async()=>({}),preview:async()=>({})};
  const ui=panel({id:'cube',labels:[{id:'pp',name:'PP'}],view:{bands:[0,1,2]},disabled:false,blocked:false,reviewOnly:true,
    api,onPreview:()=>{},onBusy:()=>{},onApplied:async()=>{}});
  try {
    await ui.flush();
    assert.match(ui.text,/逐项判断/);
    assert.match(ui.text,/模型证据/);
    assert.doesNotMatch(ui.text,/接受目录预填|采纳所选/);
    assert.equal(ui.button('接受推荐 · PP').props.disabled,false);
  } finally {ui.close();}
});

test('project reference IPC preserves only explicit preview and target scope',async()=>{
  const sent=[];
  const api=clientModule.autoClient(async(command,args)=>{sent.push([command,args.request]);return {};});
  const request={action:'freeze',selected:['r1','r2'],targets:['cube'],grouping:'object',preview:'digest'};
  await api.references('cube',request);
  assert.deepEqual(sent,[['annotations_forward',{op:'auto_references',id:'cube',body:request}]]);
});

for(const stale of [false,true]){
  test('reference review shows distances and protects the frozen round stale='+stale,async()=>{
    const reviews=[];
    const candidate={candidate_ref:'r',status:'pending',pixel_count:16,batch_allowed:!stale,risk:stale?'unknown':'normal',
      recommendation:{label_id:stale?null:'pp',reason:'区域中位谱',reference:{count:4,params:{max_angle:5,min_gap:3},
        gap:16,nearest:[{name:'PP',angle:1,object_id:'one',image:'picture',region_id:'region'},
          {name:'PE',angle:17,object_id:'two',image:'other',region_id:'second'}]}}};
    const api={models:async()=>({items:[]}),read:async()=>({status:'ready',job_ref:'job',reference_id:'frozen',
      reference_issue:stale?'参考已失效':undefined,current_revision:12,candidates:[candidate]}),
      thumbnails:async()=>({images:{}}),spectra:async()=>({}),preview:async()=>({}),review:async(_,r)=>reviews.push(r)};
    const ui=panel({id:'cube',labels:[{id:'pp',name:'PP'}],view:{bands:[0,1,2]},disabled:false,blocked:false,reviewOnly:true,
      api,onPreview:()=>{},onBusy:()=>{},onApplied:async()=>{}});
    try {
      await ui.flush();
      assert.match(ui.text,/项目参考谱/);
      assert.match(ui.text,/1.000°/);assert.match(ui.text,/17.000°/);
      assert.match(ui.text,/不代表正确率/);
      if(stale){
        assert.match(ui.text,/参考已失效/);
        assert.doesNotMatch(ui.text,/接受推荐|采纳所选/);
      }else{
        ui.button('接受推荐 · PP').props.onClick();
        await ui.flush();
        assert.equal(reviews[0].reference_id,'frozen');
        assert.equal(reviews[0].choice,'recommendation');
      }
    }finally{ui.close();}
  });
}

test('external library IPC keeps the chosen mappings and exact validated version',async()=>{
  const sent=[];
  const api=clientModule.autoClient(async(command,args)=>{sent.push([command,args.request]);return {};});
  const body={action:'apply',path:'spectra.csv',mapping:['pp',null,'pp'],sha256:'original',revision:'old',preview:'new'};
  await api.standards('cube',body);
  const scope={action:'freeze',selected:['a','b'],targets:['chosen'],grouping:'object',standard_id:'new',preview:'frozen'};
  await api.references('cube',scope);
  assert.deepEqual(sent,[['annotations_forward',{op:'auto_standards',id:'cube',body}],
    ['annotations_forward',{op:'auto_references',id:'cube',body:scope}]]);
});

test('external evidence stays visible when an archive disagrees and adoption is blocked',async()=>{
  const standard={metadata:{source:'Example',version:'v4'},alignment:'同轴直读',id:'standard-123'};
  const reference={params:{max_angle:3,min_gap:5},count:2,nearest:[
    {name:'PP',angle:1,object_id:'',image:'PP-A',region_id:'列 2'},
    {name:'PE',angle:21,object_id:'',image:'PE-A',region_id:'列 3'}]};
  const candidate={candidate_ref:'r',status:'pending',pixel_count:16,batch_allowed:false,risk:'conflict',
    recommendation:{standard,reference,project:{reference,reason:'本地对照'},archive:{label_id:'pe',reason:'归档对照'},
      label_id:null,reason:'来源冲突'}};
  const api={models:async()=>({items:[]}),read:async()=>({status:'ready',job_ref:'job',reference_id:'frozen',
    standard,current_revision:12,candidates:[candidate]}),thumbnails:async()=>({images:{}}),spectra:async()=>({}),preview:async()=>({})};
  const ui=panel({id:'cube',labels:[{id:'pp',name:'PP'},{id:'pe',name:'PE'}],view:{bands:[0,1,2]},disabled:false,blocked:false,
    reviewOnly:true,api,onPreview:()=>{},onBusy:()=>{},onApplied:async()=>{}});
  try{
    await ui.flush();
    for(const keyword of ['光谱角匹配','Example','v4','本地对照','归档对照','PP-A','PE-A','来源冲突'])assert.ok(ui.text.includes(keyword),keyword);
    assert.doesNotMatch(ui.text,/接受推荐|采纳所选/);
  }finally{ui.close();}
});
