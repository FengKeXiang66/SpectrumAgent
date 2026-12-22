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
  const {default:Card,samplingMode,validSpec,saveSamplingTable,shouldReadSampling}=await server.ssrLoadModule(root+'SamplingCard.tsx');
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
  assert.match(view('patch_mean'),/每区域上限（条）.*每类上限（条）.*随机种子（≥ 0 整数）/);
  assert.ok(view('patch_mean').includes('跳过异常值光谱（NaN / 无穷大，块内含异常则整块跳过）'));
  assert.ok(view('region_cluster').includes('跳过异常值光谱（NaN / 无穷大）'));
  for(const method of ['stride','region_mean','region_median']){
    assert.doesNotMatch(view(method),/更多参数|随机种子|跳过异常值/);
  }
  const custom=(method,options)=>view(method,{spec:{...spec,method,...options}});
  const summary=html=>html.match(/<details class="sample-options"><summary>(.*?)<\/summary>/s)?.[1];
  const patch=custom('patch_mean',{max_per_region:20,max_per_class:100,seed:0,finite_spectrum:true});
  assert.match(patch,/奇数边长.*<details class="sample-options">.*每区域上限.*<\/details>.*确认按普通表保存.*disabled="">确认执行采样/s);
  assert.match(summary(patch),/每区域 20 条.*每类 100 条.*种子 0.*跳过异常谱/);
  assert.match(summary(view('patch_mean')),/默认/);
  const cluster=custom('region_cluster',{metric:'euclidean',representative:'median',seed:7,max_per_class:100});
  assert.match(cluster,/每区域簇数 K.*<details.*聚类距离.*原始谱代表值.*随机种子/s);
  assert.match(summary(cluster),/欧氏距离.*中位数.*种子 7/);
  assert.doesNotMatch(summary(cluster),/每类/);
  const eroded=custom('eroded_mean',{minimum_retained_pixels:10,finite_spectrum:true,seed:7});
  assert.match(eroded,/腐蚀半径.*<details.*至少保留像元/s);
  assert.match(summary(eroded),/至少保留 10 像元.*跳过异常谱/);
  assert.doesNotMatch(summary(eroded),/种子/);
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
  assert.doesNotMatch(chat({card:completed,buttonAfter:'expired'}),/data-event="sampling"/);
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
  for(const label of ['8 条光谱 × 200 波段','下载通用 CSV（波长表头）','下载标准 NPZ','用此表新建训练方案','查看数据分布与类间差异'])assert.ok(result.includes(label));
  assert.doesNotMatch(result,/确认执行采样/);
  const completedView=render(h(Card,{card:completed,disabled:false,onViewer:assert.fail,act:assert.fail,send:assert.fail}));
  assert.match(completedView,/查看提取数据.*用此表新建训练方案.*<details[^>]*><summary>下载与体检<\/summary>.*下载通用 CSV.*下载标准 NPZ.*查看数据分布与类间差异.*<\/details>/s);
  assert.doesNotMatch(completedView,/<details[^>]* open|确认执行采样|secret/);
  const {default:Tables}=await server.ssrLoadModule(root+'SpectralTablesPanel.tsx');
  const session={enabled:true,state:{entries:[]}};
  const tables=render(h(Tables,{session,onSampling:assert.fail}));
  assert.match(tables,/从已标注 ENVI 采样提取新表.*分类或回归目标/);
  assert.match(tables,/<details><summary>高级／离线手动导入 CSV/);
  const source=await readFile('.'+root+'SpectralTablesPanel.tsx','utf8');
  assert.match(source,/本项目光谱表（只读）.*<CsvDatasetPreview.*高级／离线手动导入 CSV/s);
  assert.match(source,/downloadCurrent\(selected.id,'data.npz'.*下载标准 NPZ/);
  const screen=await readFile('src/screens/S01.tsx','utf8');
  assert.match(screen,/sampling.act\(\{kind:'sampling_open'/);
});
