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
  const {default:Card,samplingMode,validSpec}=await server.ssrLoadModule(root+'SamplingCard.tsx');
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
  assert.ok(validSpec(spec));
  for(const bad of [{patch_size:4},{seed:-1},{n_clusters:1},{max_per_class:0},{name:' '}]){
    assert.equal(validSpec({...spec,...bad}),false);
  }
  const result=view('region_cluster',{status:'succeeded',table_id:'table',shape:[8,200]});
  for(const label of ['8 条光谱 × 200 波段','下载通用 CSV（波长表头）','下载标准 NPZ','用此表新建训练方案','查看数据分布与类间差异'])assert.ok(result.includes(label));
  assert.doesNotMatch(result,/确认执行采样/);
  const {default:Tables}=await server.ssrLoadModule(root+'SpectralTablesPanel.tsx');
  const session={enabled:true,state:{entries:[]}};
  assert.match(render(h(Tables,{session,onSampling:assert.fail})),/从已标注 ENVI 采样提取新表/);
  const source=await readFile('.'+root+'SpectralTablesPanel.tsx','utf8');
  assert.match(source,/downloadCurrent\(selected.id,'data.npz'.*下载标准 NPZ/);
  const screen=await readFile('src/screens/S01.tsx','utf8');
  assert.match(screen,/sampling.act\(\{kind:'sampling_open'/);
});
