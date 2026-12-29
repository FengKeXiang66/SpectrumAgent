import assert from 'node:assert/strict';
import {spawnSync} from 'node:child_process';
import {readFileSync} from 'node:fs';
import {test} from 'node:test';
import {createElement} from 'react';
import {renderToStaticMarkup} from 'react-dom/server';
import {createServer} from 'vite';

test('sidebar uses public metadata and only edits unsent text',async t=>{
  const python=process.env.SPECTRUMAGENT_TEST_PYTHON;
  assert.ok(python,'set SPECTRUMAGENT_TEST_PYTHON to the validation interpreter');
  const result=spawnSync(python,['-B','-c',[
    'import sys,json',"sys.path.insert(0,'src-python')",
    'from spectrumagent.sidebar_catalog import public_catalog',
    'print(json.dumps(public_catalog()))',
  ].join(';')],{encoding:'utf8'});
  assert.equal(result.status,0,result.stderr);
  const catalog=JSON.parse(result.stdout);
  const server=await createServer({server:{middlewareMode:true,watch:null,hmr:false},appType:'custom',optimizeDeps:{noDiscovery:true}});
  t.after(()=>server.close());
  const load=file=>server.ssrLoadModule('/src/components/'+file);
  const tools=await load('assistant/sidebar-catalog.ts');
  const {ToolBrowser}=await load('assistant/ToolPanel.tsx');
  const {ToolDetail,Parameters}=await load('assistant/ToolDetail.tsx');
  const {preprocessClient}=await load('preprocess/api.ts');
  const {guideUndo}=await load('assistant/workflow-guide.ts');
  const {SCREEN_TITLE}=await server.ssrLoadModule('/src/shell/screens.ts');
  // Assistant host, data, contextual image viewer, project results and explicit page links.
  assert.deepEqual(new Set(Object.keys(SCREEN_TITLE)),new Set(['s01','s03','s04','s08',...Object.values(tools.pages)]));
  const calls=[];
  const api=preprocessClient(async(command,args)=>{calls.push([command,args]);return catalog;});
  assert.equal(await api.sidebarCatalog(),catalog);
  const session={enabled:true,records:[],workspace:{},state:{entries:[]},projects:[],request:assert.fail,
    sendAction:assert.fail,ensureSession:assert.fail,canSend:false,content:'',sendBlockedReason:'请选择项目'};
  const ctx=tools.contextOf(session);
  const props={session,catalog,active:true,onFill:assert.fail,onOpen:assert.fail};
  const render=(component,p)=>renderToStaticMarkup(createElement(component,p));
  const page=render(ToolBrowser,props);
  assert.match(page,/标准正态变量/);
  assert.match(page,/算子与工具目录/);
  assert.match(render(ToolBrowser,{...props,catalog:{...catalog,items:[]}}),/没有匹配项/);
  const all=[...tools.sections(catalog,ctx,'','全部',[],catalog.items.slice(0,4).map(i=>i.id)).values()].flat();
  assert.equal(new Set(all).size,catalog.items.length);
  assert.equal(all.length,catalog.items.length);
  for(const row of all){
    for(const option of row.variants??[row])if(option.destination)assert.ok(Object.hasOwn(tools.destinations,option.destination));
  }
  const search=q=>catalog.items.filter(i=>tools.matches(i,q));
  const snv=search('标准正态变量')[0];
  assert.ok(search('SNV').includes(snv)&&search('experiments.pipeline.snv').includes(snv));
  assert.ok(search('SG 平滑').some(i=>i.id==='spectral.savgol_smooth'));
  assert.ok(search('导数').some(i=>i.id==='spectral.savgol_derivative'));
  assert.ok(search('支持向量机').includes(search('SVM').find(i=>i.id==='model.svm')));
  assert.ok(search('experiments.history_list').length===1);
  assert.ok(search('extraction.image.stride').some(i=>i.id==='spectral.extract.stride'));
  assert.deepEqual([...tools.sections(catalog,ctx,'','收藏',[snv.id],[]).values()].flat(),[snv]);
  const ai=[...tools.sections(catalog,ctx,'','AI 可用',[],[]).values()].flat();
  assert.ok(!ai.some(i=>i.id==='service.modeling.infer'));
  const ambiguous=render(ToolDetail,{...props,item:snv,ctx});
  assert.match(ambiguous,/请选择实现/);
  assert.doesNotMatch(ambiguous,/填入对话|默认值<\/h4>/);
  const image=snv.variants.find(v=>v.path==='preprocess.image_run');
  const experiment=snv.variants.find(v=>v.path==='experiments.pipeline');
  assert.equal(tools.intent(snv),'');
  assert.equal(tools.intent(snv,snv.variants.find(v=>v.path==='preprocess.matrix')),'');
  assert.match(tools.intent(snv,image),/影像配方.*zero_std/);
  assert.doesNotMatch(tools.intent(snv,image),/ddof=1/);
  assert.match(render(Parameters,{schema:experiment.schema}),/ddof.*默认 1/);
  const original='我的原稿  ';
  const line=tools.intent(snv,experiment);
  const composer={...session,projectId:'project',canSend:true,content:original,isCurrentEpoch:()=>true};
  const edits=[];
  const last=tools.fillIntent(composer,line,value=>edits.push(value));
  const [text]=edits;
  assert.deepEqual(last,{previous:original,prompt:text});
  assert.ok(text.startsWith(original+'\n'));
  assert.match(text,/实验训练.*ddof=1/);
  tools.fillIntent({...composer,content:text},line,assert.fail);
  tools.fillIntent({...composer,isCurrentEpoch:()=>false},line,assert.fail);
  tools.fillIntent({...composer,state:{pending:{}}},line,assert.fail);
  assert.equal(guideUndo(text,{prompt:text,previous:original}),original);
  assert.equal(guideUndo(text+'补充',{prompt:text,previous:original}),undefined);
  const selected={...session,projectId:'project',activeSessionId:'session',active:{id:'session',project_id:'project'}};
  assert.equal(tools.availability(image,ctx).reason,'需选择项目');
  assert.equal(tools.availability(image,tools.contextOf(selected)).reason,'需选择图像');
  assert.equal(tools.availability(experiment,tools.contextOf(selected)).reason,'需建立训练草稿');
  const show=v=>render(ToolDetail,{...props,item:{...snv,variants:[v]},session:selected,ctx:tools.contextOf(selected)});
  assert.match(show(image),/ddof=0/);
  assert.match(show(experiment),/需建立训练草稿.*ddof.*默认 1/);
  assert.doesNotMatch(show(snv.variants.find(v=>v.path==='preprocess.matrix')),/填入对话|打开配方/);
  const history=search('experiments.history_list')[0];
  assert.equal(tools.availability(history,tools.contextOf(selected)).link,'history');
  assert.notEqual(tools.availability(history,tools.contextOf({...selected,activeSessionId:'other'})).link,'history');
  assert.deepEqual(calls,[['preprocess_forward',{request:{op:'sidebar_catalog'}}]]);
  for(const name of ['ToolPanel.tsx','ToolDetail.tsx','sidebar-catalog.ts']){
    const source=readFileSync('src/components/assistant/'+name,'utf8');
    assert.doesNotMatch(source,/\.(request|sendAction|ensureSession|sendMessage|submit|dispatch|execute)\s*\(/);
  }
});
