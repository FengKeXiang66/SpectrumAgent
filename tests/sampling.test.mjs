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
  const {default:Card,measuredTargets,shouldReadSampling}=await server.ssrLoadModule(root+'SamplingCard.tsx');
  const spec={name:'光谱',step:1,patch_size:3,seed:42,max_per_class:null,max_per_region:null,
    finite_spectrum:false,radius:1,minimum_retained_pixels:1,n_clusters:2,metric:'cosine',representative:'mean'};
  function view(method,more={}){
    const card={status:'review',review_token:'secret',spec:{...spec,method},images:2,regions:4,classes:['PE','PP'],...more};
    return render(h(Card,{card,disabled:false,act:assert.fail,send:assert.fail}));
  }
  for(const [method,label] of [['stride','单像元 · 步长 1'],['patch_mean','3 × 3 无重叠均值'],['region_mean','区域均值'],['region_cluster','每区域 2 簇']]){
    const html=view(method);
    assert.ok(html.includes(label));
    assert.match(html,/项目光谱表.*CSV.*确认采样.*取消采样/);
    assert.doesNotMatch(html,/secret|<select|<input|应用修改|disabled=""/);
  }
  const {changeSampling}=await server.ssrLoadModule(root+'SamplingCard.tsx');
  const old={review_token:'pending',spec:{...spec,cube_ids:['c'],method:'stride',export_npz:true},missing:'method'};
  const edit=changeSampling(old,{purpose:'inspect',method:'region_mean'});
  assert.deepEqual(edit,{kind:'sampling_update',review_token:'pending',spec:{...old.spec,purpose:'inspect',method:'region_mean'}});
  assert.equal(old.spec.method,'stride');
  const auto=changeSampling({...old,spec:{...old.spec,method:'patch_mean'}},{patch_size:undefined});
  assert.equal(JSON.parse(JSON.stringify(auto)).spec.patch_size,null);
  const partialUpdate=changeSampling({...old,supplied:['cube_ids','export_npz']},{purpose:'classify',method:'region_mean'});
  assert.equal(partialUpdate.spec.export_npz,true);
  assert.deepEqual(partialUpdate.spec.cube_ids,['c']);
  assert.equal('n_clusters' in partialUpdate.spec,false);
  assert.equal('patch_size' in partialUpdate.spec,false);
  const {default:Goals}=await server.ssrLoadModule(root+'SamplingGoals.tsx');
  const goals=render(h(Goals,{images:4,disabled:false,choose:assert.fail,back:assert.fail}));
  assert.match(goals,/4 张图的标注已保存.*怎么采样.*按区域采样.*分块采样.*查看标注/s);
  assert.doesNotMatch(goals,/分类|新图上色|NPZ|训练方案/);
  assert.doesNotMatch(goals,/直接用标注原图建方案/);
  let training=0;
  const actions={images:4,disabled:false,choose:assert.fail,back:assert.fail,trainDirectly:()=>training++};
  assert.match(render(h(Goals,actions)),/按区域采样.*分块采样.*直接用标注原图建方案.*查看标注/s);
  const trainButton=Goals(actions).props.children.at(-1).props.children.find(b=>b.props.children==='直接用标注原图建方案');
  assert.equal(trainButton.props.className,undefined);
  trainButton.props.onClick();
  assert.equal(training,1);
  assert.match(render(h(Goals,{...actions,disabled:true})),/<button[^>]*disabled[^>]*>直接用标注原图建方案/);
  const direct=[];
  const buttons=Goals({images:1,disabled:false,choose:choice=>direct.push(choice)}).props.children.at(-1).props.children;
  buttons[0].props.onClick();
  buttons[1].props.onClick();
  assert.deepEqual(direct,[{method:'region_mean'},{method:'patch_mean'}]);
  const {SamplingDraftActions}=await server.ssrLoadModule(root+'SamplingPreprocess.tsx');
  const requests=[];
  const options={preset:'snv',tableId:'spectra',pending:true,canTrain:true,images:['a','b'],send:action=>requests.push(action)};
  const draftActions=render(h(SamplingDraftActions,options));
  assert.match(draftActions,/仅用于探索.*不能作为独立测试依据.*用采样表建探索方案.*改用标注原图建方案/);
  const selected=view('region_mean',{status:'succeeded',table_id:'one',shape:[4,2],preset:'snv',preset_revision:1});
  assert.match(selected,/aria-pressed="true"[^>]*>SNV 标准化/);
  assert.doesNotMatch(selected,/<polyline/);
  const [tableButton,imageButton]=SamplingDraftActions(options).props.children.at(-1).props.children;
  tableButton.props.onClick();
  imageButton.props.onClick();
  assert.deepEqual(requests,[{kind:'csv_start_training',table_id:'spectra',preset:'snv'},
    {kind:'annotation_complete',cube_ids:['a','b'],preset:'snv'}]);
  const unavailable=render(h(SamplingDraftActions,{...options,images:undefined,canTrain:false}));
  assert.match(unavailable,/disabled="">用采样表建探索方案/);
  assert.doesNotMatch(unavailable,/标注原图/);
  const missing=view('stride',{missing:'method',question:'请选择取谱方式'});
  assert.match(missing,/选择采样方式.*按区域采样.*分块采样.*<details.*其他采样方式与导出.*取消采样/);
  const guide=view('region_mean',{estimated_rows:4, class_sources:{PE:1,PP:1}});
  assert.match(guide,/预计 4 条光谱.*其他采样方式与导出.*补充独立原图.*同一实物的光谱请放在同一组/);
  assert.match(guide,/改为分块采样/);
  const patch_preview={size:13,recommended:13,meets_goal:true,threshold:95,rows:6,covered:3,
    classes:[{name:'PE',total:2,covered:2,rows:4},{name:'PP',total:2,covered:1,rows:2}],
    images:[],candidates:[{size:13,covered:4}]};
  const preview=view('patch_mean',{patch_preview,estimated_rows:6,spec:{...spec,method:'patch_mean',patch_size:13}});
  assert.match(preview,/预计 6 条光谱.*覆盖 3 .*未采样 1 个.*11×11.*推荐 13×13.*15×15.*PP 覆盖率最低.*50.0%/s);
  assert.match(preview,/查看各类覆盖率与推荐依据.*确认采样/s);
  const zero=view('patch_mean',{patch_preview:{...patch_preview,rows:0,covered:0},estimated_rows:0});
  assert.match(zero,/没有符合条件的完整块.*disabled="">确认采样/s);
  const single=view('region_mean',{status:'succeeded',table_id:'one',shape:[4,2],classes:['PE'],counts:{PE:4}});
  assert.match(single,/保留原谱.*查看数据分布/);
  assert.doesNotMatch(single,/用采样表建方案|用标注原图建方案/);
  const classified=view('region_mean',{spec:{...spec,method:'region_mean',purpose:'classify'},
    status:'succeeded',table_id:'two',shape:[4,2],counts:{PE:2,PP:2}});
  assert.match(classified,/采样完成.*光谱要怎么预处理.*保留原谱.*SNV 标准化.*L2 归一化.*采样详情与导出.*查看数据分布/s);
  const checked=view('region_mean',{spec:{...spec,method:'region_mean',purpose:'classify'},
    status:'succeeded',table_id:'two',shape:[4,2],counts:{PE:2,PP:2},quality_check:{sources:2,nonfinite:0,flat:0}});
  assert.match(checked,/基础体检.*2 个来源.*未发现无效数值或恒定光谱.*训练集生成 A 数据分析报告.*划分数据.*选择预处理/s);
  const pending=view('region_mean',{spec:{...spec,method:'region_mean',purpose:'classify',cube_ids:['a','b']},
    status:'succeeded',table_id:'two',shape:[4,2],counts:{PE:2,PP:2},measurement_pending:true});
  assert.match(pending,/保留原谱.*SNV 标准化.*查看数据分布/s);
  assert.doesNotMatch(pending,/用采样表建方案|用标注原图建方案|预览第 1 条光谱/);
  assert.match(missing,/区域中位数.*单像元.*区域聚类.*可加存 NPZ/);
  assert.doesNotMatch(missing,/确认采样|<input|<select|<table|回复示例/);
  assert.match(view('stride',{missing:'method',spec:{...spec,export_npz:true}}),/将保存 CSV 和 NPZ/);
  assert.doesNotMatch(missing,/>同时保存 NPZ<|>取消加存 NPZ</);
  assert.match(view('region_mean',{spec:{...spec,method:'region_mean',export_npz:true}}),/取消加存 NPZ/);
  const followup=view('patch_mean',{missing:'patch_size',question:'请说明边长'});
  assert.match(followup,/请说明边长/);
  assert.doesNotMatch(followup,/回复示例|确认采样/);
  const review={spec:{...spec,method:'region_mean',target_kind:'regression'},regions:2,
    target_rows:['a','b'].map(key=>({key,source_id:'img'+key,name:'blend'+key,region:'r-0001'}))};
  const regression=view('region_mean',review);
  const {reviewMeasurements}=await server.ssrLoadModule(root+'SamplingCard.tsx');
  const external={...review,status:'review',external:true,review_token:'local-only'};
  const partial={values:{a:'0'},unit:'%'};
  reviewMeasurements(external,partial);
  assert.deepEqual(reviewMeasurements({...external}),partial);
  assert.match(view('region_mean',external),/外部 ENVI.*回归采样.*value="%".*value="0".*disabled="">确认采样/);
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
  assert.match(regression,/实测单位.*blenda.*blendb.*disabled="">确认采样/);
  assert.equal(measuredTargets(review,{a:'1'}),null);
  assert.equal(measuredTargets(review,{a:'',b:'4'}),null);
  assert.equal(measuredTargets(review,{a:'1e309',b:'4'}),null);
  assert.deepEqual(measuredTargets(review,{a:'0',b:'-0.25'}),{a:0,b:-0.25});
  assert.match(view('patch_mean',{spec:{...spec,method:'patch_mean',max_per_class:4000,export_npz:true}}),
    /每类最多 4000 条.*种子 42.*CSV.*NPZ/);
  assert.match(view('eroded_mean'),/腐蚀后均值.*至少保留 1 像元/);
  const cardSource=await readFile('src/components/assistant/SamplingCard.tsx','utf8');
  assert.doesNotMatch(cardSource.slice(cardSource.indexOf('const read=async'),cardSource.indexOf('async function act(')),/setActError/);
  for(const status of ['review','failed','succeeded','running']){
    const html=view('stride',{status,shape:[1,2]});
    assert.equal(html.includes('>收起</button>'),status!=='running');
  }
  const {default:Bar}=await server.ssrLoadModule(root+'AssistantBar.tsx');
  const {default:useSession}=await server.ssrLoadModule(root+'useSession.ts');
  let base;
  function Probe(){base=useSession({enabled:true,generation:1});return null;}
  render(h(Probe));
  // Exercise the real composer submit handler. No sampling or preset handler
  // may clear text locally, including on an unsuccessful send.
  for(const file of ['AssistantBar','AutoChatResults','SamplingGoals','SamplingCard','SamplingPreprocess']){
    const source=await readFile('src/components/assistant/'+file+'.tsx','utf8');
    assert.doesNotMatch(source,/samplingCommand|samplingChoice|preprocessingChoice|useChatCommand/);
  }
  const submitted=[];
  for(const content of ['看整体','看局部差异','改成 13×13','试试 SNV','为什么用 SNV','不要改方案','只看本批',
      '使用全部已保存标注','确认采样','恢复推荐','不要采样','改成 13×15','13×13合适吗','SNV然后训练','保留原谱','L2 归一化']){
    for(const canvas of [undefined,{items:[{id:'one'}]}]){
      let form;
      const session={...base,content,canSend:true,projectId:'test',chatScope:canvas,setContent:assert.fail,
        submitComposer:text=>submitted.push(text)};
      function ProbeForm(){
        const find=el=>Array.isArray(el)?el.forEach(find):el?.type==='form'?form=el:el?.props&&find(el.props.children);
        find(Bar({session,sampling:{act:assert.fail}}));
        return null;
      }
      render(h(ProbeForm));
      form.props.onSubmit({preventDefault(){}});
      assert.deepEqual(submitted.splice(0),[content]);
      assert.equal(session.content,content);
    }
  }
  const entries=[
    {event:'step',requestId:'A',data:{status:'ok',tool:'experiments.sampling_presentation',result_summary:{}}},
    {event:'clarify',requestId:'A',data:{question:'核对采样'}},
    {event:'user',requestId:'B',data:{content:'继续训练'}},
  ];
  const card={status:'review',review_token:'secret',spec:{...spec,method:'stride'},images:2,regions:4,classes:['PE']};
  const chat=patch=>render(h(Bar,{session:{...base,projectId:'test',state:{...base.state,entries}},sampling:{card,...patch}}));
  assert.match(chat({actError:'腐蚀后保留像元不足'}),/role="alert">腐蚀后保留像元不足/);
  const savedBatch=(count,status,card)=>render(h(Bar,{session:{...base,projectId:'test',activeSessionId:'s',
    active:{id:'s',project_id:'test',current_intake:{id:'batch',stage:'imported',imported_count:3,ready_count:count,image_names:[],annotation_names:[]}},
    state:{...base.state,entries}},sampling:{status,card,act:assert.fail}}));
  assert.match(savedBatch(3),/3 张图的标注已保存。下一步，怎么采样/);
  assert.doesNotMatch(savedBatch(2),/下一步采样/);
  for(const status of ['review','running','succeeded'])assert.doesNotMatch(savedBatch(3,status),/下一步采样/);
  const sampled={...card,status:'succeeded',table_id:'one',shape:[2,5]};
  assert.doesNotMatch(savedBatch(3,'succeeded',{...sampled,intake_origin:{id:'batch',count:3}}),/下一步采样/);
  for(const intake_origin of [{id:'batch',count:2},{id:'previous',count:3}]){
    const next=savedBatch(3,'succeeded',{...sampled,intake_origin});
    assert.match(next,/sampling-history.*下一步采样/s);
    assert.doesNotMatch(next,/placeholder="可以说“保留原谱/);
  }
  const guideEntries=[
    {...entries[0],data:{...entries[0].data,result_summary:{missing:'method'}}},entries[1],entries[2],
  ];
  const history=(rows,sampling)=>render(h(Bar,{session:{...base,projectId:'test',state:{...base.state,entries:rows}},sampling}));
  const waiting=history(guideEntries,{card:{...card,missing:'method'}});
  assert.equal(waiting.match(/aria-label="光谱采样方案"/g).length,1);
  assert.doesNotMatch(waiting,/查看取谱方式与回复示例/);
  const revised=[...guideEntries,{...entries[0],requestId:'B'},{...entries[1],requestId:'B'}];
  assert.match(history(revised,{card}),/核对采样.*继续训练.*采样预览.*确认采样/s);
  const archived=history(revised,undefined);
  assert.doesNotMatch(archived,/sampling-guide-history|回复示例|data-event="sampling"/);
  assert.doesNotMatch(archived,/确认采样|取消采样/);
  const anchored=chat({});
  assert.match(anchored,/核对采样.*data-event="sampling".*继续训练/s);
  assert.equal(anchored.split('data-event="sampling"').length,2);
  assert.doesNotMatch(chat({hidden:true}),/data-event="sampling"|光谱采样方案/);
  assert.match(chat({buttonAfter:''}),/data-event="sampling".*核对采样/s);
  assert.match(chat({buttonAfter:'B'}),/继续训练.*data-event="sampling"/s);
  const completed={...card,status:'succeeded',table_id:'table',shape:[185,200]};
  assert.match(chat({card:completed}),/核对采样.*采样完成.*继续训练/s);
  assert.match(chat({card:completed,buttonAfter:'latest'}),/继续训练.*采样完成.*185 条光谱.*光谱条数不等于独立样品数/s);
  assert.match(view('region_mean',{spec:{...spec,cube_ids:['one'],method:'region_mean'}}),/采样预览.*2 张图 · 4 个区域/);
  assert.equal(chat({card:completed,buttonAfter:'expired'}).match(/data-event="sampling"/g).length,1);
  assert.doesNotMatch(view('stride',{status:'failed',error:'来源已变化',shape:[1,2],table_id:'old'}),/下载|用此表/);
  assert.doesNotMatch(view('stride'),/下载/);
  assert.match(chat({card:{...card,status:'running'},buttonAfter:'expired'}),/正在采样/);
  assert.equal(shouldReadSampling('succeeded'),false); // No matching chat history
  assert.equal(shouldReadSampling('succeeded',undefined,true),true);
  assert.equal(shouldReadSampling('succeeded','succeeded',true),false);
  const verifying=chat({card,confirming:true,busy:true});
  assert.match(verifying,/正在采样.*正在核对采样请求.*<progress/s);
  assert.doesNotMatch(verifying,/确认采样|取消采样|正在核对采样方案/);
  const checking=view('stride',{progress:{stage:'verify',label:'锁定本次采样输入',completed:8,total:18,unit:'张'}});
  assert.match(checking,/正在采样.*锁定本次采样输入.*8 \/ 18 张.*<progress[^>]*max="18"[^>]*value="8"/s);
  assert.doesNotMatch(checking,/确认采样|取消采样/);
  const extracting=view('region_mean',{status:'running',progress:{stage:'extract',label:'计算光谱',completed:32,total:141,unit:'条'}});
  assert.match(extracting,/正在采样.*计算光谱.*32 \/ 141 条/s);
  const restored=chat({restored:true,card:{...completed,exports:{csv:'exports/test.csv'}}});
  assert.match(restored,/<details class="sampling-history"><summary>采样已完成.*exports\/test.csv/s);
  assert.doesNotMatch(restored,/确认采样/);
  assert.match(render(h(Card,{card:{...completed,exports:{csv:'exports/test.csv'}},sessionId:'sid'})),/采样详情与导出.*打开所在文件夹.*exports/s);
  assert.equal(shouldReadSampling('succeeded','running'),true);
  assert.equal(shouldReadSampling('succeeded','succeeded'),false);
  for(const status of ['review','running','failed'])assert.equal(shouldReadSampling(status),true);
  const result=view('region_cluster',{status:'succeeded',table_id:'table',shape:[8,200],exports:{csv:'exports/test.csv'}});
  for(const label of ['8 条光谱','每条 200 个波段','exports/test.csv','另存文件','保留原谱','查看数据分布'])assert.ok(result.includes(label));
  assert.match(view('stride',{status:'succeeded',table_id:'table',shape:[1,2],export_failed:['CSV']}),/CSV 导出失败.*无需重新采样/);
  assert.match(chat({card:{...completed,exports:{csv:'exports/example.csv'}}}).replace(/\s/g,''),/example.csv/);
  assert.doesNotMatch(result,/确认采样/);
  const regressionResult=view('region_mean',{spec:{...spec,method:'region_mean',target_kind:'regression'},
    status:'succeeded',table_id:'abcd1234-5678',shape:[4,6],target_unit:'%'});
  assert.match(regressionResult,/4 条光谱.*每条 6 个波段.*回归 · %.*查看数据分布/s);
  assert.doesNotMatch(regressionResult,/类间差异|分类/);
  const {submitSampling}=await server.ssrLoadModule(root+'SamplingCard.tsx');
  const {extractions}=await server.ssrLoadModule(root+'extraction-api.ts');
  const confirm={kind:'sampling_confirm',review_token:card.review_token,ordinary_without_complete_batches:true};
  for(const code of ['EXTRACTION_TIMEOUT','TRANSPORT','CSV_REVIEW_STALE']){
    const calls=[];
    let latest=completed;
    const stub=t.mock.method(extractions,'call',async(action,body)=>{
      calls.push(action);
      assert.equal(body.session_id,'sid');
      if(action==='prepare')throw {error:code};
      return {card:latest};
    });
    assert.equal(await submitSampling('sid',confirm),completed);
    latest={...card,status:'running'};
    assert.equal(await submitSampling('sid',confirm),latest);
    latest={...completed,review_token:'different'};
    await assert.rejects(submitSampling('sid',confirm));
    latest=card;
    await assert.rejects(submitSampling('sid',confirm));
    assert.deepEqual(calls,Array(4).fill(['prepare','current']).flat());
    stub.mock.restore();
  }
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
  const actions=[];
  function ProbeCard(){
    const fields=nodes(Card({card,owner:'p:s',act:action=>actions.push(action)}));
    for(const label of ['确认采样','取消采样'])fields.find(el=>el.props.children===label).props.onClick();
    return null;
  }
  render(h(ProbeCard));
  assert.deepEqual(actions,[{kind:'sampling_confirm',review_token:'original',ordinary_without_complete_batches:true},
    {kind:'sampling_cancel',review_token:'original'}]);
  function ProbePreset(){
    const fields=nodes(Card({card:{...card,status:'succeeded',table_id:'table',shape:[3,4]},sessionId:'s',
      act:action=>actions.push(action),send:assert.fail}));
    const preset=fields.find(el=>el.props.tableId==='table'&&el.props.choose);
    const options=nodes(preset.type(preset.props));
    options.find(el=>el.props.children==='SNV 标准化').props.onClick();
    return null;
  }
  render(h(ProbePreset));
  assert.deepEqual(actions.slice(2),[{kind:'sampling_preset',table_id:'table',review_token:'original',preset:'snv',revision:0}]);
  let filled,insert;
  function ProbeGuide(){
    const els=nodes(Guide({session:{...session,active:{id:'s',workflow_state:{stage:'empty'}},
      content:'原输入',records:[{workflow_status:'ready'}]},onFill:prompt=>filled=prompt,onSampling:assert.fail}));
    insert=els.find(el=>el.props.children==='从已保存标注提取光谱').props.onClick;
    return null;
  }
  render(h(ProbeGuide));
  insert();
  assert.match(filled,/原输入\n.*已保存.*分析目标.*取谱方式/);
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

test('sampling directory and save-copy commands are available to the desktop window',async()=>{
  const manifest=await readFile('src-tauri/build.rs','utf8');
  const {permissions}=JSON.parse(await readFile('src-tauri/capabilities/main.json','utf8'));
  assert.match(manifest,/"open_sampling_directory"/);
  assert.ok(permissions.includes('allow-open-sampling-directory'));
  assert.ok(permissions.includes('core:path:allow-join'));
  const permission=await readFile('src-tauri/permissions/autogenerated/open_sampling_directory.toml','utf8');
  assert.ok(permission.includes('commands.allow = ["open_sampling_directory"]'));
});
