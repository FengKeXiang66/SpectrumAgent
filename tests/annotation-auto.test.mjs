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
  assert.equal(api.models,undefined);
  await api.read('cube');await api.preview('cube','job','candidate');
  await api.review('cube',{job_ref:'job',candidate_ref:'candidate',revision:8,action:'accept'});
  assert.ok(calls.every(c=>c.command==='annotations_forward'));
  assert.deepEqual(calls.map(c=>c.request.op),['auto_read','auto_preview','auto_review']);
  assert.deepEqual(calls[0].request.body,{});assert.equal(calls[2].request.body.revision,8);
  assert.equal(clientModule.defaultClassMapping,undefined);
  assert.ok(!('label_id' in calls[2].request.body));
});

test('adjustment resumes the selected object on a later page and ignores unrelated jobs',async()=>{
  const candidates=Array.from({length:10},(_,i)=>({candidate_ref:'c'+i,status:'pending',pixel_count:16,
    focus_bounds:[i,0,i+4,4],recommendation:{label_id:null}}));
  for(const [jobRef,expected] of [['same',9],['other',0]]){
    let state;
    const api={read:async()=>({job_ref:'same',status:'ready',candidates}),preview:async()=>({})};
    const ui=panel({id:'cube',labels:[],api,view:null,reviewOnly:true,adjusting:true,resume:{cube:'cube',jobRef,focusRef:'c9'},
      onPreview:()=>{},onBusy:()=>{},onApplied:async()=>{},onState:v=>state=v});
    try {
      await ui.flush();assert.equal(state.focusRef,'c'+expected);
      assert.deepEqual(state.focusBounds,candidates[expected].focus_bounds);
      ui.button('查看整图').props.onClick();await ui.flush();
      assert.ok(state.overview);assert.equal(state.focusRef,undefined);
    } finally {ui.close();}
  }
});

test('one-click adoption only includes the current page and respects a manual subset',async()=>{
  const decisions=[];
  const current={status:'ready',current_revision:3,job_ref:'job',reference_id:'samples',
    candidates:Array.from({length:10},(_,i)=>({candidate_ref:'c'+i,status:'pending',risk:i===9?'unknown':'normal',
      batch_allowed:i!==9,pixel_count:20,recommendation:{reason:'样本',label_id:'pe'}}))};
  const api={read:async()=>structuredClone(current),
    preview:async()=>({png_base64:'png'}),decide:async(_,body)=>decisions.push(body)};
  const ui=panel({id:'cube',labels:[{id:'pe',name:'PE'}],view:null,disabled:false,
    blocked:false,reviewOnly:true,api,onPreview:()=>{},onBusy:()=>{},onApplied:async()=>{}});
  try{
    await ui.flush();
    ui.button('保留本页正常轮廓（7）').props.onClick();await ui.flush();
    assert.deepEqual(decisions[0].candidates,current.candidates.slice(0,7).map(r=>r.candidate_ref));
    assert.equal(decisions[0].reference_id,undefined);
    assert.equal(decisions[0].job_ref,'job');
    ui.nodes.find(n=>n.props?.['aria-label']==='勾选区域 3').props.onChange({target:{checked:true}});
    await ui.flush();
    assert.doesNotMatch(ui.text,/采纳本页/);
    ui.button('保留所选轮廓（1）').props.onClick();await ui.flush();
    assert.deepEqual(decisions[1].candidates,['c1']);
    ui.button('下一页').props.onClick();await ui.flush();
    assert.ok(ui.button('保留本页正常轮廓（2）'));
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

test('switching to the eraser keeps the preview, then refreshes it at the edited revision',async()=>{
  const previews=[];
  let revision=1;
  const api={read:async()=>({status:'ready',job_ref:'job',current_revision:revision,
    candidates:[{candidate_ref:'a',status:'pending',draft_label_id:'pp',recommendation:{label_id:'pp'}}]}),
    preview:async()=>({png_base64:'mask'+revision,revision,erase_key:'key'+revision})};
  const ui=panel({id:'cube',api,reviewOnly:true,labels:[],adjusting:true,refreshVersion:'1',
    onPreview:frame=>previews.push(frame),onBusy:()=>{},onApplied:async()=>{}});
  try {
    await ui.flush();
    assert.equal(previews.at(-1).revision,1);
    previews.length=0;
    ui.update({adjusting:false,drawing:true});
    await ui.flush();
    assert.equal(previews.at(-1).revision,1);
    revision=2;
    ui.update({refreshVersion:'2'});
    await ui.flush();
    assert.equal(previews.at(-1).revision,2);
    assert.ok(previews.every(Boolean));
  } finally { ui.close(); }
});

test('L2 displays one image label and advances with no candidate class field',async()=>{
  const reviews=[],busy=[],previews=[];let applied=0;
  const candidates=[1,2].map(n=>({candidate_ref:'c'+n,status:'pending',pixel_count:16,draft_label_id:'pp'}));
  const current={status:'ready',job_ref:'job',image_label_id:'pp',current_revision:42,candidates};
  const api={read:async()=>structuredClone(current),preview:async(_id,_job,candidate)=>({png_base64:candidate??'all'}),
    review:async(_id,body)=>{reviews.push(body);current.candidates.find(c=>c.candidate_ref===body.candidate_ref).status='accepted';}};
  const ui=panel({id:'cube',labels:[{id:'pp',name:'PP'},{id:'pe',name:'PE'}],view:{bands:[0,1,2]},disabled:false,blocked:false,
    reviewOnly:true,api,onPreview:v=>previews.push(v),onBusy:v=>busy.push(v),onApplied:async()=>{applied++;}});
  try {
    await ui.flush();
    assert.equal(reviews.length,0);assert.match(ui.text,/PP · 待核对 2/);
    assert.ok(!ui.nodes.some(n=>n.type==='select'));
    ui.button('保留').props.onClick();await ui.flush();
    assert.deepEqual(reviews,[{action:'accept',job_ref:'job',candidate_ref:'c1',revision:42}]);
    assert.equal(applied,1);assert.match(ui.text,/待核对 1/);
    assert.equal(previews.at(-1).png_base64,'c2');assert.equal(busy.at(-1),false);
  } finally {ui.close();}
});

test('unfinished manual geometry blocks candidate edits',async()=>{
  const ui=panel({id:'cube',labels:[],reviewOnly:true,disabled:false,blocked:true,
    api:{read:async()=>({status:'ready',job_ref:'j',candidates:[{candidate_ref:'a',status:'pending'}]}),preview:async()=>({})},
    onPreview:()=>{},onBusy:()=>{},onApplied:async()=>{}});
  try {await ui.flush();for(const button of ['保留','删除','拆分'])assert.equal(ui.button(button).props.disabled,true);}
  finally {ui.close();}
});

test('workbench review-only panel leaves generation and progress in the shared toolbar',async()=>{
  const ui=panel({id:'cube',labels:[],view:{bands:[0,1,2]},disabled:false,blocked:false,reviewOnly:true,
    api:{read:async()=>({status:'empty',candidates:[]})},onPreview:()=>{},onBusy:()=>{},onApplied:async()=>{}});
  try{await ui.flush();assert.ok(!ui.nodes.some(n=>n.type==='button'&&String(n.props.children).includes('生成')));
    assert.doesNotMatch(ui.text,/L[0-4]|顶部|提前生成|请选择标注方式/);assert.equal(ui.nodes.filter(n=>n.type==='progress').length,0);
  }finally{ui.close();}
});

test('L2 advances and picks on canvas without assigning another label',async()=>{
  let controller;const reviews=[],picks=[];
  let current={status:'ready',job_ref:'job',candidates:[1,2,3].map(n=>({candidate_ref:`c${n}`,status:'pending',pixel_count:16,recommendation:{label_id:null}}))};
  const api={read:async()=>structuredClone(current),preview:async()=>({png_base64:'all'}),
    pick:async(_id,_job,point)=>{picks.push(point);return {candidate_ref:'c3'};},
    review:async(_id,body)=>{reviews.push(body);current.candidates.find(c=>c.candidate_ref===body.candidate_ref).status=body.action==='accept'?'accepted':'rejected';}};
  const ui=panel({id:'cube',labels:[{id:'pe',name:'PE'},{id:'pp',name:'PP'}],view:null,disabled:false,blocked:false,reviewOnly:true,
    api,onPreview:()=>{},onBusy:()=>{},onApplied:async()=>{},onController:value=>{controller=value;}});
  try{
    await ui.flush();assert.ok(ui.button('保留'));assert.ok(ui.button('删除'));assert.ok(ui.button('拆分'));
    controller.accept();await ui.flush();assert.equal(reviews[0].candidate_ref,'c1');assert.ok(!('label_id' in reviews[0]));
    controller.pick([3,7]);await ui.flush();assert.deepEqual(picks,[[3,7]]);
    controller.accept('pp');await ui.flush();assert.equal(reviews[1].candidate_ref,'c3');
    controller.reject();await ui.flush();assert.equal(reviews[2].candidate_ref,'c2');
    assert.doesNotMatch(ui.text,/完成整图核查/);assert.doesNotMatch(ui.text,/修改已采纳类别/);
    assert.ok(reviews.every(r=>!('label_id' in r)));
  }finally{ui.close();}
});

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


test('only safe geometry on the visible page can enter a batch',async()=>{
  let controller;
  const decisions=[],reviews=[],renders=[];
  let current={status:'ready',current_revision:1, job_ref:'r',candidates:['pe','pp','pe'].map((id,i)=>({
    candidate_ref:'c'+i,status:'pending',risk:i===2?'background':'normal',batch_allowed:i!==2,pixel_count:20,
    draft_label_id:'pe',reason:i===2?'疑似背景':''}))};
  const api={read:async()=>structuredClone(current),
    preview:async(_id,_job,candidate)=>({png_base64:candidate??'all'}),thumbnails:async()=>({images:{}}),
    spectra:async(_id,_job,ref)=>({candidate_ref:ref,mean:[1,2],surround:[2,1]}),
    decide:async(_,body)=>decisions.push(body),review:async(_,body)=>{
      reviews.push(body);current.candidates.find(c=>c.candidate_ref===body.candidate_ref).status='accepted';
    }};
  const ui=panel({id:'cube',labels:[{id:'pe',name:'PE'},{id:'pp',name:'PP'}],view:null,disabled:false,
    blocked:false,reviewOnly:true,api,onPreview:v=>{if(v)renders.push(v.png_base64)},onBusy:()=>{},
    onApplied:async()=>{},onController:c=>controller=c});
  try{
    await ui.flush();
    assert.doesNotMatch(ui.text,/推荐|备选|票/);
    assert.equal(ui.nodes.filter(n=>n.type==='input'&&n.props.type==='checkbox').length,3);
    assert.match(ui.text,/保留本页正常轮廓（2）/);
    const choose=async(n,checked)=>{ui.nodes.find(x=>x.props?.['aria-label']==='勾选区域 '+n).props.onChange({target:{checked}});await ui.flush();};
    await choose(1,true);await choose(2,true);
    assert.doesNotMatch(ui.text,/保留所选轮廓/);
    ui.button('合并所选轮廓（2）').props.onClick();await ui.flush();
    const merged=decisions.shift();
    assert.equal(merged.action,'merge');assert.deepEqual(merged.candidates,['c2','c0']);
    assert.ok(!('label_id' in merged));
    await choose(1,false);await choose(2,false);
    ui.nodes.find(n=>n.props?.['aria-label']==='勾选区域 3').props.onChange({target:{checked:true}});await ui.flush();
    ui.button('保留所选轮廓（1）').props.onClick();await ui.flush();
    assert.deepEqual(decisions[0].candidates,['c1']);
    assert.match(ui.text,/疑似背景/);
    ui.button('2 · 20 px').props.onClick();await ui.flush();
    ui.button('保留').props.onClick();await ui.flush();
    assert.equal(reviews[0].candidate_ref,'c0'); assert.ok(!('label_id' in reviews[0]));
    assert.equal(renders.at(-1),'c2');
    ui.button('2 · 20 px').props.onClick();await ui.flush();controller.accept();await ui.flush();
    assert.equal(reviews[1].candidate_ref,'c1');assert.ok(!('label_id' in reviews[1]));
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
  const requests=[];
  const first=new Promise(resolve=>{resolveFirst=resolve});
  const current={status:'ready',current_revision:1,job_ref:'job',candidates:['pe','pp'].map(id=>({
    candidate_ref:id,status:'pending',risk:'normal',pixel_count:20,recommendation:{label_id:id,reason:'核对'}
  }))};
  const api={read:async()=>current,preview:async()=>({}),
    spectra:async(_,__,id)=>{
      requests.push(id);
      return id==='pe'?first:{candidate_ref:id,axis:[700,800],mean:[2,3],surround:[4,5]};
    }};
  const ui=panel({id:'cube',labels:[{id:'pe',name:'PE'},{id:'pp',name:'PP'}],view:null,reviewOnly:true,
    disabled:false,blocked:false,api,onPreview:()=>{},onBusy:()=>{},onApplied:async()=>{}});
  const chart=()=>ui.nodes.find(n=>n.type?.name==='CurveChart').props.curves;
  try {
    await ui.flush();
    assert.equal(chart(),undefined);
    assert.deepEqual(requests,[]);
    const evidence=ui.nodes.find(n=>n.type==='details' && React.Children.toArray(n.props.children)
      .some(child=>child.type==='summary' && child.props.children==='查看轮廓与光谱'));
    evidence.props.onToggle({currentTarget:{open:true}});
    await ui.flush();
    assert.deepEqual(requests,['pe']);
    ui.button('2 · 20 px').props.onClick();
    await ui.flush();
    assert.deepEqual(requests,['pe','pp']);
    assert.equal(chart().candidate_ref,'pp');
    resolveFirst({candidate_ref:'pe',axis:[700,800],mean:[0,0],surround:[1,1]});
    await ui.flush();
    assert.equal(chart().candidate_ref,'pp');
    assert.doesNotMatch(ui.text,/推荐/);
  } finally {ui.close();}
});

test('workbench undo blocks old review actions until restored candidates arrive',async()=>{
  let resolve,controller,reads=0;
  const reviews=[];
  const job={status:'ready',current_revision:1,job_ref:'same',candidates:[
    {candidate_ref:'one',status:'pending',risk:'normal',pixel_count:20,recommendation:{label_id:'pe'}}]};
  const api={read:async()=>++reads===2?new Promise(r=>{resolve=r}):job,
    preview:async()=>({}),review:async(_,body)=>reviews.push(body)};
  const ui=panel({id:'cube',labels:[{id:'pe',name:'PE'}],refreshVersion:'before',reviewOnly:true,
    disabled:false,blocked:false,api,onController:c=>controller=c,onPreview:()=>{},onBusy:()=>{},onApplied:async()=>{}});
  try {
    await ui.flush();
    assert.match(ui.text,/拆分/);
    ui.update({refreshVersion:'after'});
    await ui.flush();
    assert.doesNotMatch(ui.text,/拆分/);
    controller.accept('pe');await ui.flush();
    assert.equal(reviews.length,0);
    job.current_revision=2;
    resolve({...job});await ui.flush();
    ui.button('拆分').props.onClick();await ui.flush();
    ui.button('确认拆分').props.onClick();await ui.flush();
    assert.equal(reviews[0].revision,2);
  } finally {ui.close();}
});

test('split requires a matching preview at the displayed revision and position',async()=>{
  const requests=[],reviews=[];
  const current={status:'ready',current_revision:17,job_ref:'same',candidates:[
    {candidate_ref:'one',status:'pending',risk:'unknown',pixel_count:16,recommendation:{label_id:null}}]};
  const api={read:async()=>current,
    preview:async(_,__,___,guide)=>guide?new Promise(resolve=>requests.push({resolve,guide})): {},
    review:async(_,body)=>reviews.push(body)};
  const ui=panel({id:'cube',labels:[],view:null,reviewOnly:true,disabled:false,blocked:false,api,
    onPreview:()=>{},onBusy:()=>{},onApplied:async()=>{}});
  try {
    await ui.flush();
    ui.button('拆分').props.onClick();await ui.flush();
    assert.deepEqual(requests[0].guide,{axis:'x',position:50,revision:17});
    ui.nodes.find(n=>n.props?.['aria-label']==='拆分位置').props.onChange({target:{value:'33'}});
    await ui.flush();
    requests[0].resolve({});await ui.flush();
    assert.equal(ui.button('确认拆分').props.disabled,true);
    ui.button('确认拆分').props.onClick();await ui.flush();
    assert.equal(reviews.length,0);
    requests[1].resolve({});await ui.flush();
    assert.equal(ui.button('确认拆分').props.disabled,false);
    ui.button('确认拆分').props.onClick();await ui.flush();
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
  const candidate={candidate_ref:'c',status:'pending',pixel_count:16,draft_label_id:'pe',batch_allowed:true};
  const api={read:async()=>({status:'ready',job_ref:'job',current_revision:2,image_label_id:'pe',can_prefill:true,candidates:[candidate]}),preview:async()=>({})};
  const ui=panel({id:'cube',labels:[{id:'pe',name:'PE',color_hex:'#29807b'}],view:null,disabled:false,blocked:false,reviewOnly:true,
    api,adjusting:false,onPreview:()=>{},onBusy:()=>{},onApplied:async()=>{},onState:value=>{state=value;}});
  try{
    await ui.flush();
    assert.ok(state.canFinalize);assert.equal(state.prefilled,1);assert.equal(state.accepted,0);
    assert.match(ui.text,/待核对 1/);assert.match(ui.text,/PE/);
    assert.doesNotMatch(ui.text,/目录待核查|接受目录预填|整图已核查|非目标|筛选与批量采纳|放弃本轮/);
    ui.update({adjusting:true});await ui.flush();
    assert.ok(ui.button('删除'));
    ui.update({adjusting:false});await ui.flush();
    assert.doesNotMatch(ui.text,/非目标|筛选与批量采纳/);
  }finally{ui.close();}
});

test('whole image review hides edit controls and never selects or changes an unresolved candidate',async()=>{
  const previews=[], decisions=[];
  let controller;
  const job={status:'ready',job_ref:'job',current_revision:1,candidates:[
    {candidate_ref:'missing',status:'pending',pixel_count:16,risk:'unknown',recommendation:{label_id:null}}]};
  const api={read:async()=>job,preview:async(_,ref,candidate)=>{
    previews.push(candidate);return {};
  },review:async(_,body)=>decisions.push(body)};
  const ui=panel({id:'cube',labels:[],view:null,reviewOnly:true,adjusting:false,disabled:false,blocked:false,api,
    onPreview:()=>{},onBusy:()=>{},onApplied:async()=>{},onController:value=>controller=value});
  try {
    await ui.flush();
    assert.match(ui.text,/待核对 1/);assert.doesNotMatch(ui.text,/删除|拆分/);
    assert.ok(!controller);assert.deepEqual(previews,[undefined]);
    ui.update({adjusting:true});await ui.flush();
    assert.ok(ui.button('删除'));assert.equal(previews.at(-1),'missing');
    ui.update({adjusting:false});await ui.flush();
    assert.ok(!controller);assert.equal(previews.at(-1),undefined);assert.deepEqual(decisions,[]);
  } finally {ui.close();}
});

test('folder labels appear directly without a separate acceptance or a review write',async()=>{
  const reviews=[];
  const folder={label_id:'pp',name:'PP',token:'bound',directory:'PP',reason:''};
  const candidate={candidate_ref:'c',status:'pending',pixel_count:16,folder,draft_label_id:'pp',recommendation:{label_id:null,reason:'无模型'}};
  const api={read:async()=>({status:'ready',job_ref:'job',current_revision:12,image_label_id:'pp',candidates:[candidate],folder}),
    thumbnails:async()=>({images:{}}),spectra:async()=>({}),preview:async()=>({}),review:async(_,r)=>reviews.push(r)};
  const ui=panel({id:'cube',labels:[{id:'pp',name:'PP'}],view:{bands:[0,1,2]},disabled:false,blocked:false,reviewOnly:true,
    api,onPreview:()=>{},onBusy:()=>{},onApplied:async()=>{}});
  try {
    await ui.flush();
    assert.equal(reviews.length,0);
    assert.match(ui.text,/PP · 待核对 1/);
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

test('a segmentation warning blocks batch adoption and still allows single review',async()=>{
  const ui=panel({id:'cube',labels:[],reviewOnly:true,api:{read:async()=>({job_ref:'job',status:'ready',
    candidates:[{candidate_ref:'c',status:'pending',reason:'边缘不稳定',batch_allowed:false}]}),preview:async()=>({})},
    onPreview:()=>{},onBusy:()=>{},onApplied:async()=>{}});
  try{await ui.flush();assert.match(ui.text,/边缘不稳定/);assert.doesNotMatch(ui.text,/保留本页/);assert.ok(ui.button('保留'));}
  finally{ui.close();}
});

test('project reference IPC preserves only explicit preview and target scope',async()=>{
  const sent=[];
  const api=clientModule.autoClient(async(command,args)=>{sent.push([command,args.request]);return {};});
  const request={action:'freeze',selected:['r1','r2'],targets:['cube'],grouping:'object',preview:'digest'};
  await api.references('cube',request);
  assert.deepEqual(sent,[['annotations_forward',{op:'auto_references',id:'cube',body:request}]]);
});

for(const stale of [false,true]){
  test('purification round that goes stale prevents editing stale='+stale,async()=>{
    let controller;
    const ui=panel({id:'cube',labels:[],reviewOnly:true,api:{read:async()=>({job_ref:'job',status:'ready',
      needs_refresh:stale?'参考已失效':undefined,candidates:[{candidate_ref:'c',status:'pending',batch_allowed:true}]}),
      preview:async()=>({})},onController:v=>controller=v,onPreview:()=>{},onBusy:()=>{},onApplied:async()=>{}});
    try {await ui.flush();assert.equal(!!controller,!stale);assert.equal(ui.text.includes('参考已失效'),stale);
      assert.equal(ui.text.includes('保留本页'),!stale);}
    finally{ui.close();}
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

test('classification evidence in an old receipt cannot re-enable recommendations',async()=>{
  const ui=panel({id:'cube',labels:[],reviewOnly:true,api:{read:async()=>({job_ref:'old',status:'ready',
    needs_refresh:'旧版候选仅供回看',candidates:[{candidate_ref:'old',status:'pending',recommendation:{label_id:'pp'}}]})},
    onPreview:()=>{},onBusy:()=>{},onApplied:async()=>{}});
  try{await ui.flush();assert.match(ui.text,/旧版候选/);assert.doesNotMatch(ui.text,/推荐|保留|拆分/);assert.ok(ui.button('放弃本轮'));}
  finally{ui.close();}
});
