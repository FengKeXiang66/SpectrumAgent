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
  await api.retryOne('two','receipt');
  assert.deepEqual(calls[4].request,{op:'preparation_retry',id:'two',body:{job_ref:'receipt',target_id:'two'}});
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
  assert.equal(client.latestResult(job,['b']),undefined);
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
test('quick annotations accept saved regions without inferring object identities',()=>{
  const sample={key:'new',purpose:'reference',unregistered:false,allowed:true,object_id:''};
  const allowed={key:'old',purpose:'reference',allowed:true,object_id:'p1'};
  const choices=quick.sampleChoices([sample,allowed,
    {...sample,reason:'自动采纳'}, {...sample,reserved:true}, {...sample,mapping_excluded:true},
    {...sample,purpose:'exclude',allowed:false,unregistered:true}, {...allowed,purpose:'test'}, {...allowed,allowed:false}]);
  assert.deepEqual(choices.map(r=>r.key),['new','old']);
  // Independent physical identities cannot be inferred from a new region.
  assert.equal(choices[0].object_id,'');
  assert.equal(quick.coverage(choices).ready,false);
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
    if(ui.nodes.some(n=>n.type==='button' && n.props['aria-pressed']===false &&
        String(n.props.children).includes('最近结果'))){
      ui.button('最近结果 · 1 张').props.onClick();await ui.flush();
    }
    assert.equal(ui.button('核对已就绪图片').props.disabled,false);
  }finally{ui.close();}
});

test('without an image class neither preparation nor resegmentation can start',async()=>{
  const starts=[];
  const ui=harness({read:async()=>({status:'empty',items:[]}),start:async(_,body)=>starts.push(body)},'L2');
  try {
    ui.clearLabel(); await ui.flush();
    assert.equal(ui.button('开始自动标注 2 张').props.disabled,true);
    assert.equal(ui.button('重新分割本图').props.disabled,true);
    assert.doesNotMatch(ui.text,/归档模型|推荐类别|外部标准光谱库/);
    ui.button('开始自动标注 2 张').props.onClick();await ui.flush();
    assert.deepEqual(starts,[]);
    ui.nodes.find(n=>n.props?.['aria-label']==='统一类别').props.onChange({target:{value:'pp'}});
    await ui.flush();assert.equal(ui.button('开始自动标注 2 张').props.disabled,false);
  }finally{ui.close();}
});

function harness(api, initial='L1', onJob=()=>{}) {
  const slots=[],pending=[];let at=0,dirty=true,tree;
  const props={id:'one',projectId:'project',records:[{id:'one',display_name:'1'},{id:'two',display_name:'2'}],
    level:initial,view:{bands:[5,3,1],stretch:'auto'},imageLabel:'pp',labels:[{id:'pp',name:'PP'}],disabled:false,blocked:false,onJob,onNavigate:()=>{}};
  const hooks={
    useState(initial){const i=at++;if(!(i in slots))slots[i]=typeof initial==='function'?initial():initial;
      return [slots[i],v=>{const next=typeof v==='function'?v(slots[i]):v;if(!Object.is(next,slots[i])){slots[i]=next;dirty=true;}}];},
    useRef(initial){const i=at++;return slots[i]??(slots[i]={current:initial});},
    useEffect(fn,deps){const i=at++,prev=slots[i];if(!prev||deps.some((d,j)=>!Object.is(d,prev.deps[j])))
      pending.push(()=>{prev?.cleanup?.();slots[i]={deps,cleanup:fn()};});}
  };
  hooks.useLayoutEffect = hooks.useEffect;
  const results=compile('../src/components/annotation/PreparationResults.tsx',
    name=>name==='react'?hooks:{assignmentNames:{}});
  const loadModule=name=>name==='react'?hooks:
    name.includes('PreparationResults')?results:
    name.includes('preparation-api')?{...client,preparation:api}:
    name.includes('scheme-api')?{...compile('../src/components/annotation/scheme-api.ts',()=>({})),schemes:{check:api.check}}:
    name.includes('auto-api')?{automatic:{references:api.references??(async(_,r)=>({rows:[],quick_status:Object.fromEntries(r.targets.map(id=>[id,'new']))}))}}:
    name.includes('QuickAnnotation')?compile('../src/components/annotation/QuickAnnotation.tsx',loadModule):
    name.includes('api.ts')?{annotations:api}:
    {describeAnnotationError:e=>String(e)};
  const component=compile('../src/components/annotation/BatchPreparation.tsx',loadModule).default;
  function nodes(n,result=[]){if(!n||typeof n!=='object')return result;if(Array.isArray(n)){n.forEach(v=>nodes(v,result));return result;}
    result.push(n);nodes(n.props?.children,result);return result;}
  const text=n=>typeof n==='string'||typeof n==='number'?String(n):Array.isArray(n)?n.map(text).join(''):n?.props?text(n.props.children):'';
  return {
    async flush(){for(let n=0;n<30;n++){if(dirty){dirty=false;at=0;tree=component(props);
      // Run the real child after the parent's hooks. This harness only exercises
      // the initial results filters and the parent's start/cancel/retry callbacks.
      function renderResults(node){
        if(Array.isArray(node))return node.map(renderResults);
        if(!React.isValidElement(node))return node;
        if(node.type===results.default)return results.default(node.props);
        return node.props.children===undefined?node:React.cloneElement(node,{},renderResults(node.props.children));
      }
      tree=renderResults(tree);
      while(pending.length)pending.shift()();}
      await new Promise(resolve=>setImmediate(resolve));if(!dirty)return;}throw Error('Effects did not settle');},
    button(label){const found=nodes(tree).find(n=>n.type==='button'&&text(n)===label);assert.ok(found,`Missing button ${label}`);return found;},
    source(value){nodes(tree).find(n=>n.props?.['aria-label']==='类别来源').props.onChange({target:{value}});},
    label(value){nodes(tree).find(n=>n.props?.['aria-label']==='统一类别').props.onChange({target:{value}});},
    scope(value){nodes(tree).find(n=>n.props?.['aria-label']==='处理范围').props.onChange({target:{value}});},
    clearLabel(){props.imageLabel=null;dirty=true;},
    records(items){props.records=items;dirty=true;},
    level(value){props.level=value;dirty=true;},
    get nodes(){return nodes(tree);}, get text(){return text(tree);},
    close(){for(const slot of slots)slot?.cleanup?.();}
  };
}
const active = {job_ref:'batch',status:'running',method:'superpixels',processed_count:1,total:2,ready_count:1,failed_count:0,
  items:[{cube_id:'one',display_name:'1',status:'ready'},{cube_id:'two',display_name:'2',status:'processing'}]};

const singleBand={name:'单波段阈值',steps:[{id:'spectral_index_threshold'},{id:'connected_components'},
  {id:'spatial_check',params:{}}]};

test('six failed spectral images have distinct counts and a batch retry, including old receipts',async()=>{
  const items=Array.from({length:6},(_,i)=>({cube_id:String(i),display_name:'R_'+i,status:'failed',
    error:{code:'AUTO_CACHE_MISSING',detail:'请在生成设置中选择“重新分割本图”'}}));
  const job={...active,method:'sam',scheme:singleBand,status:'completed',total:6,processed_count:6,
    ready_count:0,failed_count:6,items};
  const ui=harness({read:async()=>job},'L2');
  try{
    ui.records(items.map(row=>({id:row.cube_id,display_name:row.display_name})));
    await ui.flush();
    ui.button('最近结果 · 6 张 · 6 张需注意').props.onClick();
    await ui.flush();
    assert.match(ui.text,/全部失败/);
    assert.doesNotMatch(ui.text,/准备完成|重新分割本图/);
    assert.match(ui.text,/重试沿用本批参数/);
    assert.equal(ui.button('重试未就绪项（6）').props.disabled,false);
  }finally{ui.close();}
});

test('empty spectral results explain oversized contours using the frozen cap',async()=>{
  const scheme=structuredClone(singleBand);
  scheme.steps[2].params.max_mask_fraction=.91;
  const job={...active,method:'sam',scheme,status:'completed',total:1,ready_count:0,empty_count:1,
    items:[{cube_id:'one',display_name:'1',status:'no_candidates',statistics:{large:1,subject_missing:true}}]};
  const ui=harness({read:async()=>job},'L2');
  try{
    await ui.flush();
    ui.button('最近结果 · 1 张 · 1 张需注意').props.onClick();
    await ui.flush();
    assert.match(ui.text,/超过整图面积的 91%/);
    assert.match(ui.text,/已过滤面积过大的轮廓 1 个/);
    assert.doesNotMatch(ui.text,/未能确定唯一主体/);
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

test('dense SAM grids are selectable, submitted and restored per project', async t => {
  const saved = new Map();
  const previous = Object.getOwnPropertyDescriptor(globalThis, 'localStorage');
  t.after(() => {
    if (previous) Object.defineProperty(globalThis, 'localStorage', previous);
    else delete globalThis.localStorage;
  });
  Object.defineProperty(globalThis, 'localStorage', {configurable: true, value: {
    getItem: key => saved.get(key), setItem: (key, value) => saved.set(key, value),
  }});
  const starts = [];
  const panel = () => harness({
    read: async () => ({status:'empty',items:[]}),
    start: async (_, body) => { starts.push(body); return {...active,method:'sam'}; },
  }, 'L2');
  const density = ui => ui.nodes.find(n => n.type === 'select' &&
    React.Children.toArray(n.props.children).some(o => o.props?.value === 48));
  for (const n of [48, 64]) {
    const ui = panel();
    try {
      await ui.flush();
      assert.deepEqual(React.Children.toArray(density(ui).props.children).map(o => o.props.value), [8,16,24,48,64]);
      density(ui).props.onChange({target:{value:String(n)}});
      ui.nodes.find(node => node.props?.['aria-label'] === '统一类别').props.onChange({target:{value:'pp'}});
      await ui.flush();
      assert.ok(ui.text.includes(`${n*n} 个网格点`));
      ui.button('开始自动标注 2 张').props.onClick();
      await ui.flush();
      assert.equal(starts.at(-1).sam.points_per_side, n);
    } finally { ui.close(); }
    const reopened = panel();
    try {
      await reopened.flush();
      assert.equal(density(reopened).props.value, n);
    } finally { reopened.close(); }
  }
});

test('one panel previews selected folders, carries advanced settings and starts only on click',async()=>{
  const starts=[], applies=[], previews=[];
  const ui=harness({
    read:async()=>({status:'empty',items:[]}),
    references:async()=>({rows:[],quick_status:{one:'new',two:'pending'},folder_directories:{one:'pe',two:'pp'},
      folder_scope:{project_id:'project',root:'data',mode:'prefill',cube_ids:['one','two'],rules:[
        {directory:'pe',name:'PE',same_class:true},{directory:'pp',name:'PP',same_class:true}]}}),
    importTreePreview:async body=>{previews.push(body);return {matched:body.cube_ids.length,changes:[],candidates:[],preview_token:'safe'};},
    importTreeApply:async body=>{applies.push(body);return {batch_id:'batch',authorized:1};},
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

test('a dark spectral scheme is opt-in and can replace an unreviewed folder contour',async()=>{
  const starts=[],checks=[];
  const scheme={id:'single',version:1,name:'单波段阈值',class_source:'folder',
    steps:['spectral_index_threshold','connected_components','spatial_check','folder'].map((id,i)=>({
      id,version:'1',params:i===0?{operator:'single',unit:'index',bands:[1],polarity:'dark',threshold:0.2}:{}
    }))};
  const ui=harness({
    check:async(_,scope,plans)=>{checks.push({scope,plans});return {checks:[{compatible:true}]};},
    read:async()=>({status:'empty',items:[]}),
    references:async()=>({rows:[],quick_status:{one:'saved',two:'pending'},folder_directories:{two:'fertile'},
      folder_scope:{project_id:'project',root:'eggs',mode:'prefill',cube_ids:['two'],
        rules:[{directory:'fertile',name:'fertile',same_class:true}]}}),
    importTreePreview:async()=>({matched:1,changes:[],candidates:[],preview_token:'safe'}),
    importTreeApply:async()=>({batch_id:'batch',authorized:1}),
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
    const picker=ui.nodes.find(n=>n.props?.source==='folder' && n.props.apply);
    assert.equal(picker.props.active,undefined);
    assert.equal(picker.props.single,true);
    assert.deepEqual(checks,[]);
    picker.props.apply(scheme);
    await ui.flush();
    await new Promise(resolve=>setTimeout(resolve,220));await ui.flush();
    assert.ok(!ui.text.includes('搜索密度'));
    ui.button('开始自动标注 1 张').props.onClick();await ui.flush();
    assert.equal(checks.length,1);
    assert.deepEqual(checks[0].scope.cube_ids,['two']);
    assert.deepEqual(checks[0].plans,[scheme]);
    assert.equal(starts[0].single_object,true);
    assert.deepEqual(starts[0].scheme,scheme);
    assert.equal(starts[0].inner_dark,undefined);
    assert.deepEqual(starts[0].cube_ids,['two']);
  }finally{ui.close();}
});

test('saved samples preview and freeze without writing configuration',async()=>{
  const calls=[],starts=[];
  const rows=['a','b','c','d'].map((key,i)=>({key,cube_id:key,label_id:i<2?'pe':'pp',
    unregistered:false,allowed:true,purpose:'reference',revision:0,object_id:'',batch:''}));
  const helpers=compile('../src/components/annotation/QuickAnnotation.tsx',name=>name.includes('auto-api')?{
    automatic:{references:async(_,body)=>{
      calls.push(body);
      return {preview:'frozen',examples:rows};
    }}}:{});
  assert.deepEqual(calls,[]);
  const token=await helpers.freezeSamples('one',{selected:rows,crossAcquisition:false},['two'],'purify');
  assert.deepEqual(calls.map(c=>c.action),['preview','freeze']);
  assert.deepEqual(calls[0].selected,rows.map(r=>r.key));
  assert.deepEqual(calls[1].targets,['two']);
  assert.deepEqual(calls.map(c=>c.edge_mode), ['purify','purify']);
  assert.equal(token,'frozen');assert.deepEqual(starts,[]);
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
    assert.equal(ui.button('开始自动标注 2 张').props.disabled,true);
    ui.label('pp');await ui.flush();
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
    assert.equal(ui.nodes.some(n=>n.type==='button' && !n.props.disabled && String(n.props.children).includes('开始自动标注')),false);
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
    assert.match(ui.text,/自动标注后可在图上修改并直接保存，也可在标注总览批量保存/);
    ui.button('开始自动标注').props.onClick();await ui.flush();
    assert.equal(starts[0].method,'sam');assert.equal(starts[0].sam.image_label_id,'pp');
    assert.ok(!('model_id' in starts[0].sam) && !('class_mapping' in starts[0].sam));
    assert.equal(starts[0].sam.edge_trim_radius,1);assert.deepEqual(starts[0].sam.view.bands,[5,3,1]);
    assert.deepEqual(starts[0].cube_ids,['one']);assert.doesNotMatch(JSON.stringify(starts[0]),/"confirm":true/);
  }finally{ui.close();}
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
    ui.records(all.slice(0,1000));await ui.flush();ui.label('pp');await ui.flush();ui.button('开始自动标注 1000 张').props.onClick();await ui.flush();
    assert.equal(calls[0].cube_ids.length,1000);
    ui.records([[1000,1000,8],[1500,1400,8],[1,4097,8]].map((shape,i)=>({...all[i],...(i===1?{shape}:{dataset:{shape}})})));
    await ui.flush();assert.match(ui.text,/跳过 2 张/);assert.match(ui.text,/img1/);
    ui.label('pp');await ui.flush();
    ui.button('开始自动标注 1 张').props.onClick();await ui.flush();
    assert.deepEqual(calls[1].cube_ids,['0']);
  } finally{ui.close();}
});

test('saved image requires explicit single-image scope and confirmation for a new density',async()=>{
  const calls=[],empty={status:'empty',items:[]},previous=globalThis.window;
  const ui=harness({
    read:async()=>empty,
    references:async()=>({rows:[],quick_status:{one:'saved',two:'new'},
      rescans:{one:{token:'saved-proof',saved:true,label_id:'pp',folder_batch:null,density:8}}}),
    start:async(_,body)=>{calls.push(body);return empty;},
  },'L2');
  try{
    await ui.flush();ui.scope('all');await ui.flush();
    assert.doesNotMatch(ui.text,/重新自动标注本图/);
    ui.scope('current');await ui.flush();
    const selects=ui.nodes.filter(n=>n.type==='select' && typeof n.props.value==='number');
    selects[1].props.onChange({target:{value:'24'}});await ui.flush();
    assert.equal(ui.button('重新自动标注本图').props.disabled,false);
    globalThis.window={confirm:()=>false};
    ui.button('重新自动标注本图').props.onClick();await ui.flush();
    assert.equal(calls.length,0);
    globalThis.window.confirm=text=>text.includes('覆盖') && text.includes('24×24');
    ui.button('重新自动标注本图').props.onClick();await ui.flush();
    assert.deepEqual(calls[0].cube_ids,['one']);
    assert.equal(calls[0].resegment_from,'saved-proof');
    assert.equal(calls[0].sam.image_label_id,'pp');
    assert.equal(calls[0].sam.points_per_side,24);
  }finally{ui.close();if(previous===undefined)delete globalThis.window;else globalThis.window=previous;}
});

test('a missing folder cache allows only confirmed single-image recovery without reapplying the folder',async()=>{
  const calls=[],empty={status:'empty',items:[]},previous=globalThis.window;
  const ui=harness({
    read:async()=>empty,
    references:async()=>({rows:[],quick_status:{one:'unavailable',two:'new'},
      rescans:{one:{token:'snapshot',folder_batch:'previous',label_id:'pp',cache_missing:true,density:24}},
      folder_directories:{two:'pp'},folder_scope:{project_id:'project',root:'data',mode:'prefill',
        cube_ids:['two'],rules:[{directory:'pp',name:'PP',same_class:true}]}}),
    importTreePreview:async()=>({preview_token:'unrelated',changes:[],candidates:[]}),
    importTreeApply:async()=>{calls.push('unexpected folder change');},
    start:async(_,body)=>{calls.push(body);return empty;},
  },'L2');
  try {
    ui.clearLabel(); await ui.flush();
    ui.scope('current'); await ui.flush();
    assert.match(ui.text,/需单图重新分割/);
    assert.equal(ui.button('开始自动标注').props.disabled,true);
    assert.equal(ui.button('重新分割本图').props.disabled,false);
    const selects=ui.nodes.filter(n=>n.type==='select' && typeof n.props.value==='number');
    selects[1].props.onChange({target:{value:'64'}}); await ui.flush();
    globalThis.window={confirm:()=>false};
    ui.button('重新分割本图').props.onClick();await ui.flush();
    assert.deepEqual(calls,[]);
    globalThis.window.confirm=message=>message.includes('PP') && message.includes('64×64');
    ui.button('重新分割本图').props.onClick();await ui.flush();
    assert.equal(calls.length,1);
    assert.deepEqual(calls[0].cube_ids,['one']);
    assert.equal(calls[0].folder_batch,'previous');
    assert.equal(calls[0].resegment_from,'snapshot');
    assert.equal(calls[0].sam.image_label_id,undefined);
    assert.equal(calls[0].sam.resegment,true);
    assert.equal(calls[0].sam.points_per_side,64);
  } finally { ui.close(); if(previous===undefined) delete globalThis.window; else globalThis.window=previous; }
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

test('old archive preferences are ignored and cannot assign a class',async()=>{
  const before=Object.getOwnPropertyDescriptor(globalThis,'localStorage');
  Object.defineProperty(globalThis,'localStorage',{configurable:true,value:{getItem:()=>JSON.stringify({modelId:'lost'})}});
  const starts=[];
  const ui=harness({read:async()=>({items:[],status:'empty'}),start:async(_,v)=>starts.push(v)},'L2');
  try{
    ui.clearLabel();await ui.flush();
    assert.doesNotMatch(ui.text,/归档模型|取消归档参与/);
    assert.equal(ui.button('开始自动标注 2 张').props.disabled,true);
    ui.button('开始自动标注 2 张').props.onClick();await ui.flush();
    assert.equal(starts.length,0);
    assert.equal(ui.nodes.find(n=>n.props?.['aria-label']==='统一类别').props.value,'');
  }finally{
    ui.close();
    if(before)Object.defineProperty(globalThis,'localStorage',before);
    else delete globalThis.localStorage;
  }
});

test('expected mapping keeps the spectral scheme selectable outside purification mode',()=>{
  const activeScheme={id:'single',version:1,name:'单波段阈值',class_source:'folder_spectral',steps:[
    {id:'spectral_index_threshold',version:'1',params:{operator:'single',bands:[0]}},
    {id:'connected_components',version:'1',params:{components:'all'}},
    {id:'spatial_check',version:'1',params:{}},
    {id:'folder_spectral',version:'1',params:{}}]};
  const slots=[],pending=[];let at=0;
  const hooks={
    useState(initial){const i=at++;if(!(i in slots))slots[i]=typeof initial==='function'?initial():initial;
      return [slots[i],v=>{slots[i]=typeof v==='function'?v(slots[i]):v;}];},
    useRef(initial){const i=at++;return slots[i]??(slots[i]={current:initial});},
    useEffect(fn,deps){const i=at++,prev=slots[i];if(!prev||deps.some((d,j)=>!Object.is(d,prev.deps[j])))
      pending.push(()=>{prev?.cleanup?.();slots[i]={deps,cleanup:fn()};});}
  };
  const picker=compile('../src/components/annotation/SchemePicker.tsx',name=>name==='react'?hooks:
    name.includes('scheme-api')?{...compile('../src/components/annotation/scheme-api.ts',()=>({invoke:()=>{throw Error('Unexpected IPC');}})),
      schemes:{catalog:async()=>({schemes:[],sam_available:true})}}:
    {describeAnnotationError:e=>String(e)}).default;
  const base={id:'one',project:'p',records:[],ids:['one'],source:'folder_spectral',refs:false,
    single:true,radius:1,minimum:16,locked:false,open:false,setOpen:()=>{},purify:()=>{},apply:()=>{}};
  function render(extra){
    at=0;
    const tree=picker({...base,...extra});
    while(pending.length)pending.shift()();
    const found=[];
    (function walk(node){if(!node||typeof node!=='object')return;if(Array.isArray(node)){node.forEach(walk);return;}
      found.push(node);walk(node.props?.children);})(tree);
    return {scheme:found.find(n=>n.props?.['aria-label']==='轮廓方案'),
      edit:found.find(n=>n.type==='button'&&/试选光谱方案|调整与试运行/.test(String(n.props?.children)))};
  }
  const mapped=render({purifying:false,active:activeScheme});
  assert.equal(mapped.scheme.props.value,'single');
  assert.ok(mapped.edit);
  const purifying=render({purifying:true,active:undefined});
  assert.equal(purifying.scheme.props.value,'sam_purify');
  assert.equal(purifying.edit,undefined);
});


test('folder SAM adjustment only selects the empty image and does not start segmentation',async()=>{
  const job={...active,method:'sam',by_folder:true,status:'completed',processed_count:2,empty_count:1,
    items:[active.items[0],{cube_id:'two',display_name:'2',status:'no_candidates'}]};
  const starts=[];
  const ui=harness({read:async()=>job,start:async(...args)=>starts.push(args)},'L2');
  try{
    await ui.flush();
    ui.button('最近结果 · 2 张 · 1 张需注意').props.onClick();await ui.flush();
    const adjust=ui.button('仅调本图参数');
    assert.equal(adjust.props.disabled,false);
    adjust.props.onClick();await ui.flush();
    assert.equal(ui.nodes.find(n=>n.props?.['aria-label']==='处理范围').props.value,'custom');
    assert.equal(ui.nodes.find(n=>n.props?.['aria-label']==='类别来源').props.value,'folder');
    const files=ui.nodes.find(n=>n.props?.className==='aq-list ap-file-list');
    assert.deepEqual(files.props.children.map(row=>[row.key,row.props.children[0].props.checked]),
      [['one',false],['two',true]]);
    assert.deepEqual(starts,[]);
  }finally{ui.close();}
});

test('same names use stable ids and a late retry cannot follow into another scope',async()=>{
  const calls=[],received=[];
  const items=['one','two'].map(cube_id=>({cube_id,display_name:'dup',status:'failed',retry_single:true}));
  const job={job_ref:'old',status:'completed',method:'sam',total:2,processed_count:2,ready_count:0,failed_count:2,items};
  let resolve;
  const ui=harness({read:async()=>job,retryOne:(...args)=>{calls.push(args);return new Promise(r=>resolve=r);}},
    'L2',r=>received.push(r.job_ref));
  try{
    await ui.flush();ui.button('最近结果 · 2 张 · 2 张需注意').props.onClick();await ui.flush();
    const retry=ui.nodes.filter(n=>n.type==='button'&&n.props.children==='重试本图')[1].props.onClick;
    retry();retry();await ui.flush();
    assert.deepEqual(calls,[['two','old']]);
    ui.records([{id:'one',display_name:'dup'}]);await ui.flush();
    resolve({...job,job_ref:'late'});await ui.flush();
    assert.deepEqual(received,['old']);
    retry();await ui.flush();assert.equal(calls.length,1);
    assert.doesNotMatch(ui.text,/重试未就绪项/);
  }finally{ui.close();}
});

test('reference controls expose purpose and grouping without a second authorization',()=>{
  const source=file=>readFileSync(new URL('../src/components/'+file+'.tsx',import.meta.url),'utf8');
  const panel=source('annotation/ReferenceDialog');
  assert.match(panel,/暂不用.*参考.*独立测试/);
  assert.match(panel,/dirty.length&&<button.*保存修改/);
  for(const file of ['annotation/ReferenceDialog','annotation/BatchPreparation','annotation/EvaluationDialog',
                      'annotation/QuickAnnotation','assistant/AnnotationReviewCard']){
    assert.doesNotMatch(source(file),/允许参考|授权|尚未授权/);
  }
});
