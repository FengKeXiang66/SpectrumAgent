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

test('live preview follows the batch cursor, never a retained result ahead of it', () => {
  const items = [
    {cube_id:'a', status:'ready', auto_job_ref:'m1'},
    {cube_id:'b', status:'failed'},
    {cube_id:'c', status:'processing'},
    {cube_id:'d', status:'ready', auto_job_ref:'m4'},
  ];
  const batch = {job_ref:'retry', method:'sam', status:'running', current_cube_id:'c', processed_count:3, items};
  const playback = client.livePreparation(batch);
  const frame = client.playbackFrame(batch,playback);
  assert.equal(frame.item,items[2]);
  assert.deepEqual(frame.order,['c']);
  assert.equal(client.playbackFrame({...batch,current_cube_id:'a',detail:{search_png:'wrong'}},playback).detail,undefined);
  assert.equal(client.livePreparation({...batch,current_cube_id:'unknown'}),null);
});

test('fallback review uses the latest result with a usable overlay',()=>{
  const items = [
    {cube_id:'a',status:'ready',auto_job_ref:'first',candidate_count:2},
    {cube_id:'b',status:'failed'},
    {cube_id:'c',status:'no_candidates'},
    {cube_id:'d',status:'ready',candidate_count:0,covered_count:1,auto_job_ref:'covered'},
    {cube_id:'e',status:'processing'},
  ];
  const job={job_ref:'batch',method:'sam',status:'running',items,current_cube_id:'e'};
  assert.equal(client.latestResult(job),items[0]);
  items[4]={cube_id:'e',status:'ready',auto_job_ref:'last',candidate_count:1};
  assert.equal(client.latestResult({...job,status:'completed'}),items[4]);
  assert.equal(client.latestResult({...job,method:'superpixels'}),undefined);
  assert.equal(client.latestResult({...job,items:items.slice(1,4)}),undefined);
});

test('queued and active SAM previews end at stop or completion and never apply to superpixels', () => {
  const items = [{cube_id:'a',status:'pending'},{cube_id:'b',status:'pending'}];
  const job = {job_ref:'batch',method:'sam',status:'queued',items};
  assert.equal(client.playbackFrame(job,client.livePreparation(job)).item,items[0]);
  assert.equal(client.livePreparation({...job,method:'superpixels'}),null);
  for (const status of ['completed','interrupted','failed','canceled']) {
    assert.equal(client.livePreparation({...job,status,current_cube_id:'b'}),null);
  }
  assert.equal(client.livePreparation(null),null);
});

test('single-image playback keeps its cursor through rapid completion, including the final image',()=>{
  const items=['a','b','c'].map(cube_id=>({cube_id,status:'pending'}));
  const job={job_ref:'batch',method:'sam',status:'queued',items};
  const cursor=client.livePreparation(job);
  assert.deepEqual(cursor.order,['a','b','c']);
  const running={...job,status:'running',current_cube_id:'b',detail:{search_png:'b-mask'},
    items:[{...items[0],status:'ready',auto_job_ref:'a-mask'},{...items[1],status:'processing'},items[2]]};
  assert.equal(client.playbackFrame(running,cursor).item.auto_job_ref,'a-mask');
  assert.equal(client.playbackFrame(running,cursor).detail,undefined);
  assert.equal(client.playbackFrame(running,{...cursor,index:1}).detail.search_png,'b-mask');
  const complete={...job,status:'completed',items:items.map((row,i)=>({...row,status:i===1?'no_candidates':'ready'}))};
  assert.equal(client.playbackFrame(complete,cursor).item.cube_id,'a');
  assert.equal(client.playbackFrame(complete,{...cursor,index:1}).item.status,'no_candidates');
  assert.equal(client.playbackFrame(complete,{...cursor,index:2}).item.cube_id,'c');
  assert.equal(client.playbackFrame(complete,{...cursor,index:3}),null);
  assert.equal(client.playbackFrame({...complete,job_ref:'other'},cursor),null);
  assert.equal(client.playbackFrame({...complete,status:'canceled'},cursor),null);
  assert.equal(client.playbackFrame(complete,null),null);
});

const quick=compile('../src/components/annotation/QuickAnnotation.tsx',()=>({}));
test('quick annotations only propose unused manual examples or active permissions',()=>{
  const sample={key:'new',purpose:'exclude',unregistered:true,allowed:false,object_id:''};
  const allowed={key:'old',purpose:'reference',allowed:true,object_id:'p1'};
  const choices=quick.sampleChoices([sample,allowed,
    {...sample,reason:'自动采纳'}, {...sample,reserved:true}, {...sample,unregistered:false},
    {...allowed,object_id:''}, {...allowed,purpose:'test'}, {...allowed,allowed:false}]);
  assert.deepEqual(choices.map(r=>r.key),['new','old']);
  assert.ok(choices[0].object_id);
  assert.equal(choices[1].object_id,'p1');
  assert.equal(sample.object_id,'');
});

test('sample coverage needs separate pictures and separate objects for each class',()=>{
  const rows=['pp','pe'].flatMap(label_id=>['a','b'].map(cube_id=>({
    label_id,cube_id,object_id:label_id+cube_id
  })));
  assert.equal(quick.coverage(rows).ready,true);
  assert.equal(quick.coverage(rows.slice(0,2)).ready,false);
  assert.equal(quick.coverage(rows.slice(0,3)).ready,false);
  assert.equal(quick.coverage([{...rows[0],object_id:' PPB '},...rows.slice(1)]).ready,false);
  assert.equal(quick.coverage([{...rows[0],cube_id:'b'},...rows.slice(1)]).ready,false);
});

test('a single ready target is reachable when the user started from a sample',async()=>{
  const ui=harness({read:async()=>({...active,method:'sam',status:'completed',ready_count:1,
    total:1,processed_count:1,items:[{cube_id:'two',status:'ready',display_name:'2'}]})},'L2');
  try{
    await ui.flush();
    ui.button('最近结果 · 1').props.onClick();await ui.flush();
    assert.equal(ui.button('核对已就绪图片').props.disabled,false);
  }finally{ui.close();}
});

test('choosing either spectral source requires the corresponding dialog before starting a job',async()=>{
  const starts=[];
  const ui=harness({read:async()=>({status:'empty',items:[]}),start:async(_,body)=>{
    starts.push(body);return {...active,method:'sam'};
  }},'L2');
  try{
    await ui.flush();
    ui.source('standard');await ui.flush();
    ui.button('打开外部标准光谱库').props.onClick();await ui.flush();
    const standard=ui.nodes.find(n=>n.props?.useVersion);
    assert.ok(standard);
    standard.props.close();await ui.flush();
    ui.source('project');await ui.flush();
    ui.button('核对人工样本').props.onClick();await ui.flush();
    const ref=ui.nodes.find(n=>n.props?.targets);
    assert.deepEqual(ref.props.targets.map(t=>t.id),['one','two']);
    assert.equal(ref.props.standard,undefined);
    assert.equal(starts.length,0);
    ref.props.start('confirmed-scope',['one']);await ui.flush();
    assert.equal(starts.length,1);
    assert.equal(starts[0].sam.reference_id,'confirmed-scope');
    assert.deepEqual(starts[0].cube_ids,['one']);
  }finally{ui.close();}
});

function harness(api, initial='L1', onJob=()=>{}, options={}) {
  const slots=[],pending=[];let at=0,dirty=true,tree;
  const props={id:'one',projectId:'project',records:[{id:'one',display_name:'1'},{id:'two',display_name:'2'}],
    level:initial,view:{bands:[5,3,1],stretch:'auto'},labels:[],disabled:false,blocked:false,onJob,onNavigate:()=>{},...options};
  const hooks={
    useState(initial){const i=at++;if(!(i in slots))slots[i]=typeof initial==='function'?initial():initial;
      return [slots[i],v=>{const next=typeof v==='function'?v(slots[i]):v;if(!Object.is(next,slots[i])){slots[i]=next;dirty=true;}}];},
    useRef(initial){const i=at++;return slots[i]??(slots[i]={current:initial});},
    useEffect(fn,deps){const i=at++,prev=slots[i];if(!prev||deps.some((d,j)=>!Object.is(d,prev.deps[j])))
      pending.push(()=>{prev?.cleanup?.();slots[i]={deps,cleanup:fn()};});}
  };
  const results=compile('../src/components/annotation/PreparationResults.tsx',name=>name==='react'?hooks:{assignmentNames:{}}).default;
  const loadModule=name=>name==='react'?hooks:
    name.includes('PreparationResults')?{default:results}:
    name.includes('preparation-api')?{...client,preparation:api}:
    name.includes('auto-api')?{automatic:{models:async()=>({items:[]}),references:api.references??(async()=>({rows:[],quick_status:{one:'new',two:'new'}}))},defaultClassMapping:()=>({})}:
    name.includes('QuickAnnotation')?compile('../src/components/annotation/QuickAnnotation.tsx',loadModule):
    name.includes('api.ts')?{annotations:api}:
    {describeAnnotationError:e=>String(e)};
  const component=compile('../src/components/annotation/BatchPreparation.tsx',loadModule).default;
  function renderResults(n){
    if(Array.isArray(n))return n.map(renderResults);
    if(n?.type===results)return results(n.props);
    return n?.props?.children?React.cloneElement(n,{},renderResults(n.props.children)):n;
  }
  function nodes(n,result=[]){if(!n||typeof n!=='object')return result;if(Array.isArray(n)){n.forEach(v=>nodes(v,result));return result;}
    result.push(n);nodes(n.props?.children,result);return result;}
  const text=n=>typeof n==='string'||typeof n==='number'?String(n):Array.isArray(n)?n.map(text).join(''):n?.props?text(n.props.children):'';
  return {
    async flush(){for(let n=0;n<30;n++){if(dirty){dirty=false;at=0;tree=renderResults(component(props));while(pending.length)pending.shift()();}
      await new Promise(resolve=>setImmediate(resolve));if(!dirty)return;}throw Error('Effects did not settle');},
    button(label){const found=nodes(tree).find(n=>n.type==='button'&&text(n)===label);assert.ok(found,`Missing button ${label}`);return found;},
    source(value){nodes(tree).find(n=>n.props?.['aria-label']==='类别来源').props.onChange({target:{value}});},
    scope(value){nodes(tree).find(n=>n.props?.['aria-label']==='处理范围').props.onChange({target:{value}});},
    records(items){props.records=items;dirty=true;},
    level(value){props.level=value;dirty=true;},
    get nodes(){return nodes(tree);}, get text(){return text(tree);},
    close(){for(const slot of slots)slot?.cleanup?.();}
  };
}
const active = {job_ref:'batch',status:'running',method:'superpixels',processed_count:1,total:2,ready_count:1,failed_count:0,
  items:[{cube_id:'one',display_name:'1',status:'ready'},{cube_id:'two',display_name:'2',status:'processing'}]};

test('review skips the project catalog until batch settings are opened',async()=>{
  const calls=[];
  const ui=harness({read:async()=>({status:'empty',items:[]}),references:async(id,req)=>{
    calls.push(req.action);return {rows:[],quick_status:{one:'new',two:'new'}};
  }},'L2',()=>{},{compact:true});
  const toggle=async open=>{
    ui.nodes.find(n=>n.props?.className==='ap-compact').props.onToggle({currentTarget:{open}});
    await ui.flush();
  };
  try{
    await ui.flush();assert.deepEqual(calls,[]);
    assert.ok(!ui.nodes.some(n=>n.props?.['aria-label']==='处理范围'));
    await toggle(true);assert.deepEqual(calls,['catalog']);
    assert.ok(ui.nodes.some(n=>n.props?.['aria-label']==='处理范围'));
    await toggle(false);ui.records([{id:'two'}]);await ui.flush();
    assert.deepEqual(calls,['catalog']);
  }finally{ui.close();}
});

test('folder suggestions bind only the selected directories and never include a protected image',()=>{
  const folder={root:'data',project_id:'p',cube_ids:['one','two'],rules:[
    {directory:'pe',name:'PE',same_class:true},{directory:'pp',name:'PP',same_class:true}]};
  const catalog={folder,directories:{one:'pe',two:'pp'}};
  const assignment={directory:'pp',label_id:'existing',same_class:true};
  const result=quick.folderRequest(catalog,['two'],{pp:assignment});
  assert.deepEqual(result.cube_ids,['two']);
  assert.deepEqual(result.rules,[assignment]);
  assert.equal(quick.folderRequest(catalog,['one','protected'],{}),undefined);
  assert.equal(quick.folderRequest(catalog,[],{}),undefined);
  assert.equal(folder.rules[1].name,'PP');
});

test('one panel previews selected folders, carries advanced settings and starts only on click',async()=>{
  const starts=[], applies=[], previews=[];
  const ui=harness({
    read:async()=>({status:'empty',items:[]}),
    references:async()=>({rows:[],quick_status:{one:'new',two:'pending'},folder_directories:{one:'pe',two:'pp'},
      folder_scope:{project_id:'project',root:'data',mode:'prefill',cube_ids:['one','two'],rules:[
        {directory:'pe',name:'PE',same_class:true},{directory:'pp',name:'PP',same_class:true}]}}),
    importTreePreview:async body=>{previews.push(body);return {matched:body.cube_ids.length,changes:[],candidates:[],preview_token:'safe'};},
    importTreeApply:async body=>{applies.push(body);return {batch_id:'batch'};},
    start:async(_,body)=>{starts.push(body);return {...active,method:'sam'};}
  },'L2');
  try{
    await ui.flush();
    assert.equal(ui.nodes.find(n=>n.props?.['aria-label']==='类别来源').props.value,'folder');
    assert.equal(ui.button('开始自动标注 2 张').props.disabled,true);
    ui.scope('custom');await ui.flush();
    await new Promise(resolve=>setTimeout(resolve,220));await ui.flush();
    assert.deepEqual(previews.map(p=>p.cube_ids),[['one']]);
    assert.equal(applies.length,0);
    assert.equal(starts.length,0);
    const settings=ui.nodes.filter(n=>n.type==='select' && typeof n.props.value==='number');
    for(const [i,value] of [2,16,64].entries())settings[i].props.onChange({target:{value}});
    await ui.flush();
    assert.equal(ui.button('开始自动标注 1 张').props.disabled,false);
    ui.button('开始自动标注 1 张').props.onClick();await ui.flush();
    assert.deepEqual(applies,[{...previews[0],preview_token:'safe'}]);
    assert.deepEqual(starts[0].cube_ids,['one']);
    assert.equal(starts[0].folder_batch,'batch');
    assert.equal(starts[0].inner_dark,undefined);
    assert.equal(starts[0].sam.edge_trim_radius,2);
    assert.equal(starts[0].sam.points_per_side,16);
    assert.equal(starts[0].sam.min_pixels,64);
  }finally{ui.close();}
});

test('inner ring extraction is opt-in and can replace an unreviewed folder contour',async()=>{
  const starts=[];
  const ui=harness({
    read:async()=>({status:'empty',items:[]}),
    references:async()=>({rows:[],quick_status:{one:'saved',two:'pending'},folder_directories:{two:'fertile'},
      folder_scope:{project_id:'project',root:'eggs',mode:'prefill',cube_ids:['two'],
        rules:[{directory:'fertile',name:'fertile',same_class:true}]}}),
    importTreePreview:async()=>({matched:1,changes:[],candidates:[],preview_token:'safe'}),
    importTreeApply:async()=>({batch_id:'batch'}),
    start:async(_,body)=>{starts.push(body);return {...active,method:'sam'};}
  },'L2');
  const toggle=async(text,checked)=>{
    const label=ui.nodes.find(n=>n.type==='label' && String(n.props.children).includes(text));
    label.props.children[0].props.onChange({target:{checked}});
    await ui.flush();
  };
  try{
    await ui.flush();
    assert.ok(!ui.text.includes('只标亮环内的暗区'));
    await toggle('每张图只有一个目标',true);
    await toggle('只标亮环内的暗区',true);
    await new Promise(resolve=>setTimeout(resolve,220));await ui.flush();
    assert.ok(!ui.text.includes('搜索密度'));
    ui.button('开始自动标注 1 张').props.onClick();await ui.flush();
    assert.equal(starts[0].single_object,true);
    assert.equal(starts[0].inner_dark,true);
    assert.deepEqual(starts[0].cube_ids,['two']);
  }finally{ui.close();}
});

test('manual samples share scope and freeze only after explicit authorization',async()=>{
  const calls=[],starts=[];
  const rows=['a','b','c','d'].map((key,i)=>({key,cube_id:key,label_id:i<2?'pe':'pp',
    unregistered:true,allowed:false,purpose:'exclude',revision:0,object_id:'',batch:''}));
  const ui=harness({
    read:async()=>({status:'empty',items:[]}),
    references:async(_,body)=>{
      if(body.action==='catalog')return {rows,quick_status:{one:'saved',two:'pending'}};
      calls.push(body);
      return {preview:'frozen',examples:rows};
    },
    start:async(_,body)=>{starts.push(body);return {...active,method:'sam'};}
  },'L2');
  try {
    await ui.flush();
    assert.equal(ui.nodes.find(n=>n.props?.['aria-label']==='类别来源').props.value,'project');
    assert.deepEqual(calls,[]);
    ui.button('授权并标注 1 张').props.onClick(); await ui.flush();
    assert.deepEqual(calls.map(c=>c.action),['configure','preview','freeze']);
    assert.deepEqual(calls[2].targets,['two']);
    assert.deepEqual(calls.slice(1).map(c=>c.edge_mode), ['spectral','spectral']);
    assert.deepEqual(calls.slice(1).map(c=>c.angle_limit), [15,15]);
    assert.deepEqual(starts[0].cube_ids,['two']);
    assert.equal(starts[0].sam.reference_id,'frozen');
    assert.equal(starts[0].folder_batch,undefined);
  } finally {ui.close();}
});

test('only initiating a batch or retry requests automatic progress following',async()=>{
  const events=[];
  const running={...active,method:'sam',current_cube_id:'two'};
  const ui=harness({
    read:async()=>({job_ref:null,status:'empty',items:[]}),
    start:async()=>running,
    cancel:async()=>({...running,status:'canceled'}),
    retry:async()=>({...running,job_ref:'retry'})
  },'L2',(job,started)=>events.push([job.job_ref,started]));
  try{
    await ui.flush();ui.scope('all');await ui.flush();
    for(const title of ['开始自动标注 2 张','停止准备','重试未就绪项（1）']){
      ui.button(title).props.onClick();await ui.flush();
    }
    assert.deepEqual(events,[[null,false],['batch',true],['batch',false],['retry',true]]);
  }finally{ui.close();}
});

test('actual batch toolbar starts one method for the scope and keeps one progress bar across all levels',async()=>{
  const starts=[],cancels=[],retries=[];let current={job_ref:null,status:'empty',items:[]};
  const api={read:async()=>structuredClone(current),start:async(_id,body)=>{starts.push(body);current=structuredClone(active);return current;},
    cancel:async(_id,ref)=>{cancels.push(ref);current={...active,status:'canceled'};return current;},
    retry:async(_id,ref)=>{retries.push(ref);current={...active,job_ref:'retry',status:'queued'};return current;}};
  const ui=harness(api);
  try{
    await ui.flush();ui.scope('all');await ui.flush();ui.button('提前生成超像素').props.onClick();await ui.flush();
    assert.equal(starts.length,1);assert.deepEqual(starts[0].cube_ids,['one','two']);assert.equal(starts[0].method,'superpixels');
    assert.equal(ui.nodes.filter(n=>n.type==='progress').length,1);
    ui.level('L2');await ui.flush();
    assert.doesNotMatch(ui.text,/开始自动标注/);
    assert.equal(ui.nodes.filter(n=>n.type==='progress').length,1);assert.match(ui.text,/正在准备.*超像素/);
    assert.equal(starts.length,1); // Level changes never schedule another operation.
    ui.level('L0');await ui.flush();assert.equal(ui.nodes.filter(n=>n.type==='progress').length,1);
    ui.button('停止准备').props.onClick();await ui.flush();assert.deepEqual(cancels,['batch']);
    ui.button('重试未就绪项（1）').props.onClick();await ui.flush();assert.deepEqual(retries,['batch']);
    assert.equal(ui.nodes.filter(n=>n.type==='progress').length,1);
  }finally{ui.close();}
});

test('automatic preparation defaults to remaining images and supports current image with default erosion and never confirms labels',async()=>{
  const starts=[];const ui=harness({read:async()=>({status:'empty',items:[]}),start:async(_id,body)=>{
    starts.push(body);return {...active,method:'sam'};}},'L2');
  try{
    await ui.flush();
    assert.doesNotMatch(ui.text,/L[0-4]|半自动|未开放/);
    assert.equal(ui.nodes.find(n=>n.props?.['aria-label']==='处理范围').props.value,'remaining');
    ui.scope('current');await ui.flush();
    assert.match(ui.text,/生成候选后，在工作台核查并确认保存/);
    ui.button('开始自动标注').props.onClick();await ui.flush();
    assert.equal(starts[0].method,'sam');assert.equal(starts[0].sam.model_id,null);
    assert.equal(starts[0].sam.edge_trim_radius,1);assert.deepEqual(starts[0].sam.view.bands,[5,3,1]);
    assert.deepEqual(starts[0].cube_ids,['one']);assert.match(ui.text,/正在准备/);
  }finally{ui.close();}
});

test('overview requests per-image bands, manual view detects incompatible targets',async()=>{
  const calls=[], empty={status:'empty',job_ref:null,items:[]};
  for(const overview of [true,false]){
    const ui=harness({read:async()=>empty,start:async(_,body)=>{calls.push(body);return empty;}},'L2',()=>{},{overview});
    try{
      ui.records([{id:'one',display_name:'first',shape:[640,1691,8]},{id:'two',display_name:'second',shape:[640,1445,4]}]);
      await ui.flush();ui.scope('all');await ui.flush();
      const start=ui.button('开始自动标注 2 张');
      assert.equal(start.props.disabled,!overview);
      if(!overview)assert.match(ui.text,/手选波段超出「second」/);
      start.props.onClick();await ui.flush();
    }finally{ui.close();}
  }
  assert.equal(calls.length,1);
  assert.equal(calls[0].auto_bands,true);
});

test('fine grid search is opt-in and is sent with the SAM request',async()=>{
  const calls=[],empty={status:'empty',job_ref:null,items:[]};
  const ui=harness({read:async()=>empty,start:async(_,body)=>{calls.push(body);return empty;}},'L2',()=>{},{overview:true});
  try {
    ui.records([{id:'one',display_name:'first',shape:[640,1691,200]}]);await ui.flush();ui.scope('all');await ui.flush();
    const density=ui.nodes.find(n=>n.type==='select' && n.props.value===8);
    assert.match(ui.text,/精细 · 24×24/);
    density.props.onChange({target:{value:'24'}});await ui.flush();
    assert.match(ui.text,/去边 1 px/);
    ui.button('开始自动标注 1 张').props.onClick();await ui.flush();
    assert.equal(calls[0].sam.points_per_side,24);
    assert.equal(calls[0].sam.edge_trim_radius,1);
  } finally {ui.close();}
});

test('scope warns before 1001, accepts 1000 and lists oversized images without submitting them',async()=>{
  const calls=[], empty={status:'empty',job_ref:null,items:[]};
  const ui=harness({read:async()=>empty,start:async(_,body)=>{calls.push(body);return empty;}},'L2');
  const all=Array.from({length:1001},(_,i)=>({id:String(i),display_name:'img'+i}));
  try{
    ui.records(all);await ui.flush();ui.scope('all');await ui.flush();
    assert.match(ui.text,/每批最多 1000 张/);
    assert.equal(ui.button('开始自动标注').props.disabled,true);
    ui.button('开始自动标注').props.onClick();await ui.flush();assert.equal(calls.length,0);
    ui.records(all.slice(0,1000));await ui.flush();ui.button('开始自动标注 1000 张').props.onClick();await ui.flush();
    assert.equal(calls[0].cube_ids.length,1000);
    ui.records([[1500,1000,8],[1501,1000,8],[1,4097,8]].map((shape,i)=>({...all[i],...(i===1?{shape}:{dataset:{shape}})})));
    await ui.flush();assert.match(ui.text,/跳过 2 张/);assert.match(ui.text,/img1/);
    ui.button('开始自动标注 1 张').props.onClick();await ui.flush();
    assert.deepEqual(calls[1].cube_ids,['0']);
  } finally{ui.close();}
});

test('explicit resegmentation needs confirmation and targets only the current image',async()=>{
  const calls=[],empty={status:'empty',items:[]},previous=globalThis.window;
  const ui=harness({read:async()=>empty,start:async(_,body)=>{calls.push(body);return empty;}},'L2');
  try{
    await ui.flush();
    globalThis.window={confirm:()=>false};
    ui.button('重新分割本图').props.onClick();await ui.flush();
    assert.equal(calls.length,0);
    globalThis.window.confirm=()=>true;
    ui.button('重新分割本图').props.onClick();await ui.flush();
    assert.equal(calls[0].sam.resegment,true);
    assert.deepEqual(calls[0].cube_ids,['one']);
  }finally{ui.close();if(previous===undefined)delete globalThis.window;else globalThis.window=previous;}
});

test('missing remembered archive needs an explicit choice before another reference update',async()=>{
  const before=Object.getOwnPropertyDescriptor(globalThis,'localStorage');
  Object.defineProperty(globalThis,'localStorage',{configurable:true,value:{getItem:()=>JSON.stringify({modelId:'lost'})}});
  const starts=[];
  const ui=harness({read:async()=>({items:[],status:'empty'}),start:async(_,v)=>starts.push(v)},'L2');
  try{
    await ui.flush();
    assert.match(ui.text,/归档模型已不可用/);
    assert.equal(ui.button('开始自动标注 2 张').props.disabled,true);
    ui.source('project');await ui.flush();
    assert.equal(ui.button('核对人工样本').props.disabled,true);
    ui.source('standard');await ui.flush();
    assert.equal(ui.button('打开外部标准光谱库').props.disabled,true);
    ui.button('打开外部标准光谱库').props.onClick();
    assert.equal(starts.length,0);
    ui.button('取消归档参与').props.onClick();await ui.flush();
    assert.equal(ui.button('打开外部标准光谱库').props.disabled,false);
    assert.equal(starts.length,0);
  }finally{
    ui.close();
    if(before)Object.defineProperty(globalThis,'localStorage',before);
    else delete globalThis.localStorage;
  }
});
