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

test('automatic IPC stays on fixed annotation operations, with explicit canvas revision',async()=>{
  const calls=[];const api=clientModule.autoClient(async(command,args)=>{calls.push({command,...args});return {};});
  assert.equal(api.models,undefined);
  await api.read('cube');await api.preview('cube','job');
  await api.decide('cube',{job_ref:'job',point:[3,4],erase_key:'key',revision:8,action:'remove_region'});
  assert.ok(calls.every(c=>c.command==='annotations_forward'));
  assert.deepEqual(calls.map(c=>c.request.op),['auto_read','auto_preview','auto_decide']);
  assert.deepEqual(calls[0].request.body,{});assert.equal(calls[2].request.body.revision,8);
  assert.equal(clientModule.defaultClassMapping,undefined);
  assert.ok(!('label_id' in calls[2].request.body));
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
        if((publication||folders)&&tree?.props.ref)tree.props.ref.current={showModal(){},close(){}};
        while(pending.length)pending.shift()();}
      await new Promise(resolve=>setImmediate(resolve));if(!dirty)return;
    }throw Error('Component effects did not settle');},
    button(label){const found=nodes(tree).find(n=>n.type==='button'&&text(n)===label);assert.ok(found,`Missing button: ${label}`);return found;},
    get nodes(){return nodes(tree);},
    get text(){return text(tree);},
    close(){for(const slot of slots)slot?.cleanup?.();}
  };
}

test('sidebar and number keys can only request a confirmed whole-image change',()=>{
  const file=ts.createSourceFile('workbench.tsx',readFileSync(new URL('../src/components/annotation/AnnotationWorkbench.tsx',import.meta.url),'utf8'),ts.ScriptTarget.Latest,true,ts.ScriptKind.TSX);
  let handler;function visit(n){if(ts.isVariableDeclaration(n)&&n.name.getText(file)==='selectLabel')handler=n.initializer.getText(file);else ts.forEachChild(n,visit);}visit(file);
  assert.ok(handler);
  const code=ts.transpileModule(`const selectLabel=${handler};`,{compilerOptions:{target:ts.ScriptTarget.ES2022,module:ts.ModuleKind.None}}).outputText;
  const changes=[];
  const execute=new Function('working','labels','readOnly','busyRef','clickingRef','autoState','imageLabel','draftRevision',
    'window','execute','api','id',code+'return selectLabel;');
  for(const confirmed of [false,true]){
    const choose=execute({image_class:{region_count:2}},[{id:'pe',name:'PE'}],false,{}, {},{},'pp',7,
      {confirm:()=>confirmed},async fn=>{fn();return false},{imageClass:(...v)=>changes.push(v)},'cube');
    choose('pe');assert.equal(changes.length,Number(confirmed));
  }
  assert.deepEqual(changes,[['cube',7,'pp','pe']]);
});


test('batch summary rejects untrusted clicks, supports focused keys and retries only failures',async()=>{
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
    const button={ownerDocument:{activeElement:null}};
    click({detail:0,isTrusted:true,currentTarget:button});
    click({detail:2});await ui.flush();assert.deepEqual(submitted,[]);
    let prevented=0;
    for(const key of ['Enter',' '])ui.button('确认保存所选 2 张').props.onKeyDown({key,repeat:true,preventDefault:()=>prevented++});
    assert.equal(prevented,2);
    button.ownerDocument.activeElement=button;
    click({detail:0,isTrusted:true,currentTarget:button});click({detail:1});click({detail:2});await ui.flush();
    assert.deepEqual(submitted,['A,B']);assert.deepEqual(completed,[false]);
    assert.deepEqual(previews,[['A'],['A','B'],['B']]);
    assert.match(ui.text,/磁盘满/);
    assert.equal(ui.nodes.filter(n=>n.type==='input').length,2);
    assert.doesNotMatch(ui.text,/A · 已保存/);
    ui.button('确认保存所选 1 张').props.onClick({detail:1});await ui.flush();
    assert.deepEqual(submitted,['A,B','B']);assert.deepEqual(completed,[false,true]);
  }finally{ui.close();}
});

test('the inspector previews and submits only this image, even with a preparation batch',async()=>{
  for (const [intent,button] of [['next','保存并下一张'],['single','保存本图']]) {
    const previews=[],submitted=[];
    const ui=panel({inline:true,id:'A',intent,batchRef:'job',note:'',
      images:[{id:'A',name:'first'},{id:'B',name:'other'}],initialIds:['A','B'],
      cancel:()=>{},complete:async()=>{}},0,{
      summary:async(id,ids,note,include,ref)=>{
        previews.push([id,ids,include,ref]);
        return {operation:'one',items:[{cube_id:'A',issues:[]}]};
      },
      cancel:async()=>{},submit:async(id,summary)=>{
        submitted.push(summary.items.map(row=>row.cube_id));
        return {results:[{cube_id:'A',saved:{export:{ok:true}}}]};
      }
    });
    try{
      await ui.flush();
      assert.deepEqual(previews,[['A',['A'],true,'job']]);
      assert.equal(ui.text,button);
      ui.button(button).props.onClick({detail:1});await ui.flush();
      assert.deepEqual(submitted,[['A']]);
      assert.doesNotMatch(ui.text,/保存未完成/);
    }finally{ui.close();}
  }
});

test('batch fallback rechecks only eligible members and rejects a callback from a previous scope',async()=>{
  const previews=[],submitted=[];
  const images=['A','B'].map(id=>({id,name:id}));
  const ui=panel({id:'A',intent:'batch',images,initialIds:['A','B'],batchRef:'batch',includeContours:true,
    note:'',cancel(){},complete:async()=>{}},0,{
    summary:async(id,ids,note,include,ref,defaults)=>{
      previews.push([ids,defaults]);
      return {operation:defaults?null:'narrow',items:ids.map(cube_id=>({
        cube_id,filename:cube_id,regions:1,issues:cube_id==='B'?['未就绪']:[]
      }))};
    },
    cancel:async()=>{},submit:async(id,summary)=>submitted.push(summary)
  });
  try{
    await ui.flush();
    assert.deepEqual(previews,[[['A','B'],true],[['A'],false]]);
    const old=ui.button('确认保存所选 1 张').props;
    assert.equal(old.disabled,false);
    ui.update({images:images.slice(1)});await ui.flush();
    old.onClick({detail:1});await ui.flush();
    assert.deepEqual(submitted,[]);
    assert.match(ui.text,/范围已变化/);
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

test('folder labels appear directly without a separate acceptance or a review write',async()=>{
  const reviews=[], states=[];
  const folder={label_id:'pp',name:'PP',token:'bound',directory:'PP',reason:''};
  const candidate={candidate_ref:'c',status:'pending',pixel_count:16,folder,draft_label_id:'pp',recommendation:{label_id:null,reason:'无模型'}};
  const api={read:async()=>({status:'ready',job_ref:'job',current_revision:12,image_label_id:'pp',candidates:[candidate],folder}),
    preview:async()=>({revision:12,erase_key:'key'}),review:async(_,r)=>reviews.push(r)};
  const ui=panel({id:'cube',labels:[{id:'pp',name:'PP'}],view:{bands:[0,1,2]},disabled:false,blocked:false,reviewOnly:true,
    api,onState:v=>states.push(v),onPreview:()=>{},onBusy:()=>{},onApplied:async()=>{}});
  try {
    await ui.flush();
    assert.equal(reviews.length,0);
    assert.equal(states.at(-1).imageLabel,'pp');
    assert.doesNotMatch(ui.text,/待核对/);
    assert.ok(!ui.nodes.some(n=>n.type==='select'));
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

test('project reference IPC preserves only explicit preview and target scope',async()=>{
  const sent=[];
  const api=clientModule.autoClient(async(command,args)=>{sent.push([command,args.request]);return {};});
  const request={action:'freeze',selected:['r1','r2'],targets:['cube'],grouping:'object',preview:'digest'};
  await api.references('cube',request);
  assert.deepEqual(sent,[['annotations_forward',{op:'auto_references',id:'cube',body:request}]]);
});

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

test('classification evidence in an old receipt cannot re-enable recommendations',async()=>{
  const ui=panel({id:'cube',labels:[],reviewOnly:true,api:{read:async()=>({job_ref:'old',status:'ready',
    needs_refresh:'旧版候选仅供回看',candidates:[{candidate_ref:'old',status:'pending',recommendation:{label_id:'pp'}}]})},
    onState:()=>{},onPreview:()=>{},onBusy:()=>{},onApplied:async()=>{}});
  try{await ui.flush();assert.match(ui.text,/旧版候选/);assert.doesNotMatch(ui.text,/推荐|保留|拆分/);assert.ok(ui.button('放弃本轮'));}
  finally{ui.close();}
});

test('automatic annotation requests just the full image, including after undo',async()=>{
  const calls=[],frames=[],states=[];
  let revision=4;
  const api={read:async()=>({job_ref:'job',status:'ready',current_revision:revision,
    candidates:Array.from({length:185},(_,i)=>({candidate_ref:'r'+i,status:'pending',pixel_count:42}))}),
    preview:async(...args)=>{calls.push(args);return {erase_key:'key',revision};}};
  const ui=panel({id:'cube',api,refreshVersion:'initial',onState:s=>states.push(s),
    onPreview:v=>frames.push(v),onBusy:()=>{}});
  try{
    await ui.flush();
    assert.equal(states.at(-1).pending,185);
    assert.equal(frames.at(-1).revision,4);
    assert.doesNotMatch(ui.text,/核对|下一页|拆分|保留|候选/);
    assert.ok(!ui.nodes.some(n=>n.type==='img'||n.type==='input'));
    revision=5;
    ui.update({refreshVersion:'undo'});await ui.flush();
    assert.equal(frames.at(-1).revision,5);
    assert.deepEqual(calls,[['cube','job'],['cube','job']]);
  }finally{ui.close();}
});

test('canvas clicks use the displayed revision and only left click invokes SAM',async()=>{
  const file=ts.createSourceFile('workbench.tsx',readFileSync(new URL('../src/components/annotation/AnnotationWorkbench.tsx',import.meta.url),'utf8'),ts.ScriptTarget.Latest,true,ts.ScriptKind.TSX);
  let handler;function visit(n){if(ts.isVariableDeclaration(n)&&n.name.getText(file)==='editRegion')handler=n.initializer.getText(file);else ts.forEachChild(n,visit);}visit(file);
  const code=ts.transpileModule(`const editRegion=${handler};`,{compilerOptions:{target:ts.ScriptTarget.ES2022,module:ts.ModuleKind.None}}).outputText;
  const calls=[];
  const click=new Function('calls',`
    const ready=true,busyRef={},autoPreview={erase_key:'key'},autoState={jobRef:'job'},draftRevision=8;
    const pointView={current:null},samConfig={},id='cube',loadTicket={current:0},alive={current:true},edgeTrimRadius=()=>0,edgeTrim={};
    const execute=async fn=>fn(),api={samView:async()=>({view_ref:'v'}),samPredict:async(_,body)=>{calls.push(body.prompt);return {candidate_ref:'sam'};}};
    const autoApi={decide:async(_,body)=>{calls.push(body);}};
    let eraseReady=true;
    ${code}
    return async (...args)=>{eraseReady=args[2]??true;await editRegion(...args);};
  `)(calls);
  await click([3,5],true);
  await click([3,6],false);
  await click([3,7],true,false);
  const frame={job_ref:'job',revision:8,erase_key:'key'};
  assert.deepEqual(calls,[{...frame,point:[3,5],action:'remove_region'},
    {points:[[3,6]],point_labels:[1]},{...frame,point:[3,6],action:'fill_region',sam_ref:'sam'}]);
});
