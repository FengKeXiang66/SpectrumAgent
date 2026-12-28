import test from 'node:test';
import assert from 'node:assert/strict';
import {readFile} from 'node:fs/promises';
import {createElement as h} from 'react';
import {renderToStaticMarkup as render} from 'react-dom/server';
import {createServer} from 'vite';

test('sampling modes, explicit confirmation and published table actions',async t=>{
  const server=await createServer({server:{middlewareMode:true,watch:null,hmr:false},appType:'custom'});
  t.after(()=>server.close());
  const root='/src/components/assistant/';
  const {default:Card,samplingMode,measuredTargets,validSpec,saveSamplingTable,shouldReadSampling}=await server.ssrLoadModule(root+'SamplingCard.tsx');
  const spec={name:'光谱',step:1,patch_size:3,seed:42,max_per_class:null,max_per_region:null,
    finite_spectrum:false,radius:1,minimum_retained_pixels:1,n_clusters:2,metric:'cosine',representative:'mean'};
  function view(method,more={}){
    const card={status:'review',review_token:'secret',spec:{...spec,method},images:2,regions:4,classes:['PE','PP'],...more};
    return render(h(Card,{card,disabled:false,act:assert.fail,send:assert.fail}));
  }
  for(const [method,mode,label] of [['stride',0,'采样步长'],['patch_mean',0,'奇数边长'],['region_mean',1,'代表谱'],['region_cluster',2,'每区域簇数 K']]){
    assert.equal(samplingMode(method),mode);
    const html=view(method);
    assert.ok(html.includes(label));
    assert.match(html,/disabled="">确认执行采样/);
    assert.doesNotMatch(html,/secret/);
    assert.equal(html.includes('聚类距离'),mode===2);
  }
  const review={spec:{...spec,method:'region_mean',target_kind:'regression'},regions:2,
    target_rows:['a','b'].map(key=>({key,source_id:'img'+key,name:'blend'+key,region:'r-0001'}))};
  const regression=view('region_mean',review);
  const {reviewMeasurements}=await server.ssrLoadModule(root+'SamplingCard.tsx');
  const external={...review,status:'review',external:true,review_token:'local-only'};
  const partial={values:{a:'0'},unit:'%'};
  reviewMeasurements(external,partial);
  assert.deepEqual(reviewMeasurements({...external}),partial);
  assert.match(view('region_mean',external),/外部 ENVI.*目标类型.*value="%".*value="0".*disabled="">确认执行采样/);
  assert.deepEqual(reviewMeasurements({...external,review_token:'new'}),{values:{},unit:''});
  reviewMeasurements({...external,status:'running'});
  assert.deepEqual(reviewMeasurements(external),{values:{},unit:''});
  const bound={...external,target_rows:external.target_rows.map(row=>({...row,measurement_ref:'mask-'+row.key}))};
  const initial={unit:'mg',values:{a:'0',b:'-0.25'}};
  reviewMeasurements(bound,initial,'p:1');
  reviewMeasurements(bound,partial,'p:partial');
  assert.deepEqual(reviewMeasurements({...bound},undefined,'p:partial'),partial);
  assert.deepEqual(reviewMeasurements({...bound,external:false},undefined,'p:partial'),
    {values:{},unit:'',check:['a','b']});
  const again={...bound,review_token:'different',spec:{...bound.spec,method:'stride',step:4}};
  assert.deepEqual(reviewMeasurements(again,undefined,'p:1'),initial);
  assert.deepEqual(reviewMeasurements(again,undefined,'q:1'),{unit:'',values:{}});
  assert.deepEqual(reviewMeasurements({...again,target_rows:again.target_rows.toReversed().map(r=>({...r,key:'new'+r.key}))},undefined,'p:1'),
    {unit:'mg',values:{newa:'0',newb:'-0.25'}});
  for(const patch of [{source_id:'other'},{measurement_ref:'changed'}]){
    const modified={...again,target_rows:[{...again.target_rows[0],...patch},again.target_rows[1]]};
    assert.deepEqual(reviewMeasurements(modified,undefined,'p:1'),{unit:'mg',values:{b:'-0.25'},check:['a']});
  }
  assert.deepEqual(reviewMeasurements({...again,target_unit:'g'},undefined,'p:1'),{unit:'g',values:{},check:['a','b']});
  const different={...again,target_rows:again.target_rows.map(row=>({...row,source_id:'another-source'}))};
  assert.deepEqual(reviewMeasurements(different,undefined,'p:1'),{unit:'',values:{},check:['a','b']});
  const changing={...initial,unit:'g',check:['a','b']};
  reviewMeasurements(again,changing,'unit-test');
  assert.deepEqual(reviewMeasurements(bound,undefined,'unit-test'),changing);
  assert.match(regression,/实测单位.*blenda.*blendb.*disabled="">确认执行采样/);
  assert.equal(measuredTargets(review,{a:'1'}),null);
  assert.equal(measuredTargets(review,{a:'',b:'4'}),null);
  assert.equal(measuredTargets(review,{a:'1e309',b:'4'}),null);
  assert.deepEqual(measuredTargets(review,{a:'0',b:'-0.25'}),{a:0,b:-0.25});
  assert.match(view('patch_mean'),/每区域上限（条）.*每类上限（条）.*随机种子（≥ 0 整数）/);
  assert.ok(view('patch_mean').includes('跳过异常值光谱（NaN / 无穷大，块内含异常则整块跳过）'));
  assert.ok(view('region_cluster').includes('跳过异常值光谱（NaN / 无穷大）'));
  for(const [file,path,message] of [['readable.csv','光谱-wavelengths.csv','已保存通用 CSV。'],['data.npz','光谱.npz','已保存标准 NPZ。']]){
    let written;
    const choose=async ({defaultPath})=>defaultPath;
    assert.equal(await saveSamplingTable('光谱','id',file,choose,async (...args)=>{written=args}),message);
    assert.deepEqual(written,['id',file,path]);
    assert.equal(await saveSamplingTable('','id',file,async opts=>{assert.equal(opts.defaultPath,file);return null},assert.fail),'');
  }
  const cardSource=await readFile('src/components/assistant/SamplingCard.tsx','utf8');
  assert.doesNotMatch(cardSource.slice(cardSource.indexOf('const read=async'),cardSource.indexOf('async function act(')),/setActError/);
  for(const status of ['review','failed','succeeded','running']){
    const html=view('stride',{status,shape:[1,2]});
    assert.equal(html.includes('>隐藏</button>'),status!=='running');
  }
  const {default:Bar}=await server.ssrLoadModule(root+'AssistantBar.tsx');
  const {default:useSession}=await server.ssrLoadModule(root+'useSession.ts');
  let base;
  function Probe(){base=useSession({enabled:true,generation:1});return null;}
  render(h(Probe));
  const entries=[
    {event:'step',requestId:'A',data:{status:'ok',tool:'experiments.sampling_presentation',result_summary:{}}},
    {event:'clarify',requestId:'A',data:{question:'核对采样'}},
    {event:'user',requestId:'B',data:{content:'继续训练'}},
  ];
  const card={status:'review',review_token:'secret',spec:{...spec,method:'stride'},images:2,regions:4,classes:['PE']};
  const chat=patch=>render(h(Bar,{session:{...base,projectId:'test',state:{...base.state,entries}},sampling:{card,...patch}}));
  assert.match(chat({actError:'腐蚀后保留像元不足'}),/role="alert">腐蚀后保留像元不足/);
  const anchored=chat({});
  assert.match(anchored,/核对采样.*data-event="sampling".*继续训练/s);
  assert.equal(anchored.split('data-event="sampling"').length,2);
  assert.doesNotMatch(chat({hidden:true}),/data-event="sampling"|光谱采样方案/);
  assert.match(chat({buttonAfter:''}),/data-event="sampling".*核对采样/s);
  assert.match(chat({buttonAfter:'B'}),/继续训练.*data-event="sampling"/s);
  const completed={...card,status:'succeeded',table_id:'table',shape:[185,200]};
  assert.match(chat({card:completed}),/核对采样.*光谱采样 · 已完成.*继续训练/s);
  assert.match(chat({card:completed,buttonAfter:'latest'}),/继续训练.*光谱采样 · 已完成.*项目全部已保存标注.*光谱行数不代表独立实物数/s);
  assert.match(view('region_mean',{spec:{...spec,cube_ids:['one'],method:'region_mean'}}),/指定图片的已保存标注/);
  assert.equal(chat({card:completed,buttonAfter:'expired'}).match(/data-event="sampling"/g).length,1);
  assert.doesNotMatch(view('stride',{status:'failed',error:'来源已变化',shape:[1,2],table_id:'old'}),/下载|用此表/);
  assert.doesNotMatch(view('stride'),/下载/);
  assert.equal(await saveSamplingTable('取消','id','readable.csv',async()=>null,assert.fail),'');
  assert.match(chat({card:{...card,status:'running'},buttonAfter:'expired'}),/光谱采样 · 执行中/);
  assert.equal(shouldReadSampling('succeeded'),false); // Restored session, no live task.
  assert.equal(shouldReadSampling('succeeded','running'),true);
  assert.equal(shouldReadSampling('succeeded','succeeded'),false);
  for(const status of ['review','running','failed'])assert.equal(shouldReadSampling(status),true);
  assert.ok(validSpec(spec));
  for(const bad of [{patch_size:4},{seed:-1},{n_clusters:1},{max_per_class:0},{name:' '}]){
    assert.equal(validSpec({...spec,...bad}),false);
  }
  const result=view('region_cluster',{status:'succeeded',table_id:'table',shape:[8,200]});
  for(const label of ['8 条光谱 × 200 波段','下载通用 CSV（波长表头）','下载标准 NPZ','用此表新建训练方案','查看数据分布'])assert.ok(result.includes(label));
  assert.doesNotMatch(result,/确认执行采样/);
  const regressionResult=view('region_mean',{spec:{...spec,method:'region_mean',target_kind:'regression'},
    status:'succeeded',table_id:'abcd1234-5678',shape:[4,6],target_unit:'%'});
  assert.match(regressionResult,/4 条光谱 × 6 波段.*abcd1234.*连续目标回归 · %.*查看数据分布/s);
  assert.doesNotMatch(regressionResult,/类间差异|分类/);
  const {default:Tables}=await server.ssrLoadModule(root+'SpectralTablesPanel.tsx');
  const session={enabled:true,state:{entries:[]}};
  const tables=render(h(Tables,{session,onSampling:assert.fail}));
  assert.match(tables,/从已标注 ENVI 采样提取新表.*分类或回归目标/);
  assert.match(tables,/<details><summary>高级／离线手动导入 CSV/);
  const source=await readFile('.'+root+'SpectralTablesPanel.tsx','utf8');
  assert.match(source,/本项目光谱表（只读）.*<CsvDatasetPreview.*高级／离线手动导入 CSV/s);
  assert.match(source,/downloadCurrent\(selected.id,'data.npz'.*下载标准 NPZ/);
  assert.match(render(h(Tables,{session,samplingStatus:'review',onSampling:assert.fail})),/继续核对采样方案.*新建并替换当前方案/);
  assert.doesNotMatch(render(h(Tables,{session,samplingStatus:'running',onSampling:assert.fail})),/新建采样方案|替换当前方案/);
});

test('guide and project entries use the actual screen callbacks and never replace a pending review',async t=>{
  const server=await createServer({server:{middlewareMode:true,watch:null,hmr:false},appType:'custom'});
  t.after(()=>server.close());
  const load=name=>server.ssrLoadModule('/src/components/assistant/'+name);
  const {default:Screen}=await server.ssrLoadModule('/src/screens/S01.tsx');
  const {default:Guide}=await load('WorkflowGuidePanel.tsx');
  const {default:Bar}=await load('AssistantBar.tsx');
  const {default:Tables}=await load('SpectralTablesPanel.tsx');
  const {default:Card}=await load('SamplingCard.tsx');
  const {extractions}=await load('extraction-api.ts');
  const calls=[];
  let epoch=1,refresh=0;
  const session={enabled:true,canSend:true,projectId:'p',content:'',records:[],state:{entries:[]},
    selectionEpoch:1,isCurrentEpoch:n=>n===epoch,activeSessionId:'s',ensureSession:async()=>'s',
    sendAction:assert.fail,refreshSession:async()=>{refresh++;}};
  const card={status:'review',review_token:'original',classes:['PE'],images:1,regions:1,
    spec:{name:'original',cube_ids:['a'],method:'region_mean'}};
  let read=()=>({card});
  extractions.call=async(action,body)=>{
    assert.equal(body.session_id,'s');
    calls.push(body.ui_action?.kind??action);
    if(action==='current'){assert.equal(body.sampling,true);return read();}
    return card;
  };
  function nodes(el){
    if(Array.isArray(el))return el.flatMap(nodes);
    return el?.props?[el,...nodes(el.props.children)]:[];
  }
  function form(owner,review_token='original'){
    let fields;
    function Probe(){
      fields=nodes(Card({card:{...card,review_token},owner,act:assert.fail}));
      return null;
    }
    render(h(Probe));
    return {name:fields.find(n=>n.props.maxLength===100).props,
      ordinary:fields.find(n=>n.props.type==='checkbox')?.props,
      dirty:fields.some(n=>n.props.children==='应用修改并核对')};
  }
  form('p:s').ordinary.onChange({target:{checked:true}});
  assert.equal(form('p:s').ordinary.checked,true);
  form('p:s').name.onChange({target:{value:'edited'}});
  assert.equal(form('p:s').name.value,'edited');
  assert.equal(form('p:s').dirty,true);
  for(const other of [form('q:s'),form('p:another'),form('p:s','new')]){
    assert.equal(other.name.value,'original');
    assert.equal(other.ordinary.checked,false);
  }
  assert.equal(card.spec.name,'original');
  function controls(active){
    session.active=active;
    let buttons,bar;
    function Probe(){
      const screen=nodes(Screen({session,initialTab:'tables'}));
      const props=type=>screen.find(el=>el.type===type).props;
      bar=props(Bar);
      buttons=[...nodes(Guide(props(Guide))),...nodes(Tables(props(Tables)))];
      return null;
    }
    render(h(Probe));
    return {click(label){
      const button=buttons.find(el=>el.type==='button'&&el.props.children===label);
      assert.ok(button&&!button.props.disabled,label);
      button.props.onClick();
    },bar};
  }
  const active={id:'s',workflow_state:{stage:'sampling_review',sampling:'review'}};
  const tick=()=>new Promise(setImmediate);
  for(const workflow_actions of [undefined,{objects:[{domain:'sampling',kind:'draft',label:'采样',
    actions:[{action:'edit',phase:'available'}]}]}]){
    const {click,bar}=controls({...active,workflow_actions});
    click('打开采样卡');click('打开采样卡');await tick();
    click('继续核对采样方案');await tick();
    bar.onOpenExtraction();await tick();
    assert.deepEqual(calls.splice(0),['current','current','current']);
  }
  assert.equal(refresh,0);
  read=()=>{throw Error('offline');};
  controls(active).click('打开采样卡');await tick();
  read=()=>({card:null});
  controls(active).click('打开采样卡');await tick();
  assert.deepEqual(calls.splice(0),['current','current']);
  controls(active).click('从项目全部已保存标注新建并替换当前方案');await tick();
  controls({id:'s'}).click('从已标注 ENVI 采样提取新表');await tick();
  assert.deepEqual(calls.splice(0),['sampling_open','current','sampling_open']);
  const {bar}=controls(active);
  let finish;
  read=()=>new Promise(resolve=>finish=resolve);
  bar.onOpenExtraction();await tick();epoch++;
  finish({card:{...card,status:'succeeded'}});await tick();
  bar.onOpenExtraction();await tick();
  assert.deepEqual(calls,['current']);
  assert.equal(refresh,2);
});
