import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import test from 'node:test';
import React from 'react';
import ts from 'typescript';

function compile(file, require) {
  const source = ts.transpileModule(readFileSync(new URL(file,import.meta.url),'utf8'), {
    fileName:file, compilerOptions:{target:ts.ScriptTarget.ES2022,module:ts.ModuleKind.CommonJS,jsx:ts.JsxEmit.React}}).outputText;
  const exports={}; new Function('React','require','exports',source)(React,require,exports); return exports;
}
const client = compile('../src/components/annotation/preparation-api.ts',()=>({invoke:()=>{throw Error('Unexpected IPC');}}));
test('preparation IPC exposes only fixed annotation batch operations',async()=>{
  const calls=[];const api=client.preparationClient(async(command,args)=>{calls.push({command,...args});return {};});
  await api.start('cube',{request_id:'request',cube_ids:['one','two'],method:'superpixels'});
  await api.read('cube');await api.cancel('cube','receipt');await api.retry('cube','receipt');
  assert.ok(calls.every(c=>c.command==='annotations_forward'));
  assert.deepEqual(calls.map(c=>c.request.op),['preparation_start','preparation_read','preparation_cancel','preparation_retry']);
  assert.deepEqual(calls[0].request.body.cube_ids,['one','two']);
  assert.deepEqual(calls[2].request.body,{job_ref:'receipt'});
});

function harness(api, initial='L1') {
  const slots=[],pending=[];let at=0,dirty=true,tree;
  const props={id:'one',projectId:'project',records:[{id:'one',display_name:'1'},{id:'two',display_name:'2'}],
    level:initial,view:{bands:[5,3,1],stretch:'auto'},labels:[],disabled:false,blocked:false,onJob:()=>{},onNavigate:()=>{}};
  const hooks={
    useState(initial){const i=at++;if(!(i in slots))slots[i]=typeof initial==='function'?initial():initial;
      return [slots[i],v=>{const next=typeof v==='function'?v(slots[i]):v;if(!Object.is(next,slots[i])){slots[i]=next;dirty=true;}}];},
    useRef(initial){const i=at++;return slots[i]??(slots[i]={current:initial});},
    useEffect(fn,deps){const i=at++,prev=slots[i];if(!prev||deps.some((d,j)=>!Object.is(d,prev.deps[j])))
      pending.push(()=>{prev?.cleanup?.();slots[i]={deps,cleanup:fn()};});}
  };
  const component=compile('../src/components/annotation/BatchPreparation.tsx',name=>name==='react'?hooks:
    name.includes('preparation-api')?{...client,preparation:api}:
    name.includes('auto-api')?{automatic:{models:async()=>({items:[]})},defaultClassMapping:()=>({})}:
    {describeAnnotationError:e=>String(e)}).default;
  function nodes(n,result=[]){if(!n||typeof n!=='object')return result;if(Array.isArray(n)){n.forEach(v=>nodes(v,result));return result;}
    result.push(n);nodes(n.props?.children,result);return result;}
  const text=n=>typeof n==='string'||typeof n==='number'?String(n):Array.isArray(n)?n.map(text).join(''):n?.props?text(n.props.children):'';
  return {
    async flush(){for(let n=0;n<30;n++){if(dirty){dirty=false;at=0;tree=component(props);while(pending.length)pending.shift()();}
      await new Promise(resolve=>setImmediate(resolve));if(!dirty)return;}throw Error('Effects did not settle');},
    button(label){const found=nodes(tree).find(n=>n.type==='button'&&text(n)===label);assert.ok(found,`Missing button ${label}`);return found;},
    level(value){props.level=value;dirty=true;},
    get nodes(){return nodes(tree);}, get text(){return text(tree);},
    close(){for(const slot of slots)slot?.cleanup?.();}
  };
}
const active = {job_ref:'batch',status:'running',method:'superpixels',processed_count:1,total:2,ready_count:1,failed_count:0,
  items:[{cube_id:'one',display_name:'1',status:'ready'},{cube_id:'two',display_name:'2',status:'processing'}]};

test('actual batch toolbar starts one method for the scope and keeps one progress bar across all levels',async()=>{
  const starts=[],cancels=[],retries=[];let current={job_ref:null,status:'empty',items:[]};
  const api={read:async()=>structuredClone(current),start:async(_id,body)=>{starts.push(body);current=structuredClone(active);return current;},
    cancel:async(_id,ref)=>{cancels.push(ref);current={...active,status:'canceled'};return current;},
    retry:async(_id,ref)=>{retries.push(ref);current={...active,job_ref:'retry',status:'queued'};return current;}};
  const ui=harness(api);
  try{
    await ui.flush();ui.button('提前生成超像素').props.onClick();await ui.flush();
    assert.equal(starts.length,1);assert.deepEqual(starts[0].cube_ids,['one','two']);assert.equal(starts[0].method,'superpixels');
    assert.equal(ui.nodes.filter(n=>n.type==='progress').length,1);
    ui.level('L2');await ui.flush();
    assert.equal(ui.button('提前生成 SAM 区域').props.disabled,true);
    assert.equal(ui.nodes.filter(n=>n.type==='progress').length,1);assert.match(ui.text,/超像素 · 正在准备/);
    assert.equal(starts.length,1); // Level changes never schedule another operation.
    ui.level('L0');await ui.flush();assert.equal(ui.nodes.filter(n=>n.type==='progress').length,1);
    ui.button('停止准备').props.onClick();await ui.flush();assert.deepEqual(cancels,['batch']);
    ui.button('重试未就绪项').props.onClick();await ui.flush();assert.deepEqual(retries,['batch']);
    assert.equal(ui.nodes.filter(n=>n.type==='progress').length,1);
  }finally{ui.close();}
});

test('L2 batch preparation generates regions with default erosion and never confirms labels',async()=>{
  const starts=[];const ui=harness({read:async()=>({status:'empty',items:[]}),start:async(_id,body)=>{
    starts.push(body);return {...active,method:'sam'};}},'L2');
  try{
    await ui.flush();ui.button('提前生成 SAM 区域').props.onClick();await ui.flush();
    assert.equal(starts[0].method,'sam');assert.equal(starts[0].sam.model_id,null);
    assert.equal(starts[0].sam.edge_trim_radius,1);assert.deepEqual(starts[0].sam.view.bands,[5,3,1]);
    assert.deepEqual(starts[0].cube_ids,['one','two']);assert.match(ui.text,/核对类别并保存后才计入区域标注/);
  }finally{ui.close();}
});
