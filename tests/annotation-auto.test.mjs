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

// Run the actual component effects and handlers with deterministic hook state.
function panel(props, revision=42){
  const slots=[],effects=[],pending=[];let at=0,dirty=true,tree;
  const hooks={
    useState(initial){const i=at++;if(!(i in slots))slots[i]=typeof initial==='function'?initial():initial;
      return [slots[i],value=>{const next=typeof value==='function'?value(slots[i]):value;if(!Object.is(next,slots[i])){slots[i]=next;dirty=true;}}];},
    useRef(initial){const i=at++;return slots[i]??(slots[i]={current:initial});},
    useEffect(fn,deps){const i=at++,previous=slots[i];if(!previous||deps.some((d,j)=>!Object.is(d,previous.deps[j]))){
      pending.push(()=>{previous?.cleanup?.();slots[i]={deps,cleanup:fn()};});}}
  };
  const component=compile('../src/components/annotation/AutomaticPanel.tsx',name=>name==='react'?hooks:
    name.includes('auto-api')?clientModule:name.includes('draft-api')?{drafts:{get:async()=>({revision})}}:
    {describeAnnotationError:e=>String(e)}).default;
  function nodes(node,result=[]){if(!node||typeof node!=='object')return result;
    if(Array.isArray(node)){node.forEach(n=>nodes(n,result));return result;}
    result.push(node);nodes(node.props?.children,result);return result;}
  const text=node=>typeof node==='string'||typeof node==='number'?String(node):Array.isArray(node)?node.map(text).join(''):node?.props?text(node.props.children):'';
  return {
    async flush(){for(let n=0;n<30;n++){
      if(dirty){dirty=false;at=0;tree=component(props);while(pending.length)pending.shift()();}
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
    assert.match(ui.text,/顶部提前生成 SAM 区域/);assert.equal(ui.nodes.filter(n=>n.type==='progress').length,0);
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
    await ui.flush();assert.equal(ui.nodes.filter(n=>['button','select'].includes(n.type)).length,0);
    controller.accept('pe');await ui.flush();assert.equal(reviews[0].candidate_ref,'c1');assert.equal(reviews[0].label_id,'pe');
    controller.pick([3,7]);await ui.flush();assert.deepEqual(picks,[[3,7]]);
    controller.accept('pp');await ui.flush();assert.equal(reviews[1].candidate_ref,'c3');
    controller.reject();await ui.flush();assert.equal(reviews[2].candidate_ref,'c2');
    assert.match(ui.text,/本图候选已核对完成/);assert.equal(ui.nodes.filter(n=>n.type==='button').length,0);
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
