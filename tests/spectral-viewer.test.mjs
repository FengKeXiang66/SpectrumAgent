import test from 'node:test';
import assert from 'node:assert/strict';
import {readFile} from 'node:fs/promises';
import {createElement as h} from 'react';
import {renderToStaticMarkup as render} from 'react-dom/server';
import {createServer} from 'vite';

test('spectral viewer in the project work panel',async t=>{
  const server=await createServer({server:{middlewareMode:true,watch:null,hmr:false},appType:'custom'});
  t.after(()=>server.close());
  const root='/src/components/assistant/';
  const {default:Viewer}=await server.ssrLoadModule(root+'WorkViewer.tsx');
  const {SpectralContent}=await server.ssrLoadModule(root+'SpectralDataViewer.tsx');
  const {default:Sampling}=await server.ssrLoadModule(root+'SamplingCard.tsx');
  const show=(target,sessionId)=>render(h(Viewer,{target,sessionId,onOpen:assert.fail}));
  assert.match(show(null),/打开本地 CSV \/ NPZ \/ MAT/);
  assert.doesNotMatch(show(null),/最近配对/);
  assert.match(show(null,'s'),/查看最近配对预览/);
  const local=show({kind:'local_file',path:'D:/private/test.csv'});
  assert.match(local,/test.csv.*GB18030.*只读浏览 · 未导入项目/);
  assert.doesNotMatch(local,/private/);
  assert.match(show({kind:'spectral_table',tableId:'t',name:'采样表'}),/采样表.*项目光谱表/);

  const data={
    fields:[{name:'X',shape:[40,100],dtype:'float64'},{name:'y',shape:[40],dtype:'int64'}],
    selected:{matrix_key:'X',label_key:'y'},
    stats:{n_rows:40,n_bands:100,dtype:'float64',nan_count:2,inf_count:1,zero_count:4,zero_ratio:.001,
      saturated_count:5,min:0,p50:.5,max:2,target_summary:{kind:'categorical',column:'y',missing_count:0,
        total_classes:1,counts:[{label:'PE',count:40}]}},
    table:{offset:0,limit:20,band_offset:0,total_bands:100,filtered_rows:40,band_headers:['900 nm','910 nm'],
      meta_columns:[],rows:[{row_index:0,meta:{},values:[null,1]}]},
    curves:{x_values:[900,910],x_label:'波长',series:[
      {kind:'class_mean',label:'PE 均值',id:'cls',y_values:[1,2]},
      {kind:'row',row_index:0,label:'第 1 行',id:'row:0',y_values:[null,1]}]},
  };
  const html=render(h(SpectralContent,{data,change:assert.fail}));
  for(const text of ['光谱矩阵','波长轴','标签列','样品列','字段结构明细','NaN 2','Inf 1','饱和数 5',
    'PE 均值','<svg','<path','清空选中行','均值 + 单谱叠加','上一组波段','下一组波段','上一页','下一页','900 nm','sv-selected'])
    assert.ok(html.includes(text),text);
  assert.match(render(h(SpectralContent,{data:{...data,curves:{series:[]}},change:assert.fail})),/没有可绘制/);
  const content=patch=>render(h(SpectralContent,{data:{...data,...patch},change:assert.fail}));
  const fields=[...data.fields,...['source_name','groups','region_id','cluster_id','cluster_size','custom'].map(name=>({name,shape:[40],dtype:'int64'})),
    {name:'wavelengths_nm',shape:[100],dtype:'float64'},{name:'aux',shape:[3,2],dtype:'float32'},
    {name:'extra',shape:[100],dtype:'float64'},{name:'raw',shape:[],dtype:'object',note:'不支持对象类型'}];
  const archive=content({source:{format:'npz'},fields});
  assert.match(archive,/<details open=""><summary>字段结构明细/);
  for(const note of ['每行一条光谱','波段波长轴','标签或连续目标值','来源高光谱图像名称','分组标识','标注区域编号',
    '区域聚类簇编号','对应聚类簇包含的像元数量','一维向量（与行数一致）','一维向量（与波段数一致）','二维数值矩阵','不支持对象类型'])
    assert.ok(archive.includes(note),note);
  assert.match(content({fields,selected:{...data.selected,sample_key:'custom'}}),/custom<\/td>.*?样品或观测编号/);
  assert.doesNotMatch(await readFile('src/components/assistant/SpectralDataViewer.tsx','utf8'),/allow_pickle|np\.load/);
  for(const format of ['csv','csv_v3','legacy_readonly']){
    const csv=content({fields:[],selected:null,source:{format},stats:{...data.stats,wavelength_min:900,wavelength_max:1890},
      table:{...data.table,meta_columns:['source_id','col','batch_id','y'].map(key=>({key,label:key}))}});
    assert.match(csv,/<details><summary>列结构明细.*来源图标识.*像元列坐标.*采集批次标识.*标签或连续目标值.*光谱波段列.*100 列.*900–1890/s);
    assert.doesNotMatch(csv,/区域聚类簇编号/);
  }
  const card={spec:{name:'test',method:'stride'},status:'succeeded',table_id:'t',shape:[3,2],classes:[]};
  assert.match(render(h(Sampling,{card,onViewer:assert.fail})),/查看光谱表/);
  const panel=await readFile('src/components/assistant/SpectralTablesPanel.tsx','utf8');
  assert.match(panel,/onViewTable\(selected.id,selected.name\).*在查看器中浏览/);
});

test('CSV and NPZ prediction details are selectable for both task types',async t=>{
  const server=await createServer({server:{middlewareMode:true,watch:null,hmr:false},appType:'custom'});
  t.after(()=>server.close());
  const {default:Viewer,PredictionRows}=await server.ssrLoadModule('/src/components/assistant/InferenceResultsView.tsx');
  const files=[0,1].map(file_index=>({file_index,name:'file-'+file_index,total:3,classified:3,excluded:0,counts:{1:3}}));
  for(const kind of ['csv','npz']){
    for(const task_type of ['classification','regression']){
      const result={run_id:'run',model_id:'model',task_type,kind,files,classes:task_type==='classification'?{1:'PE'}:{}};
      const html=render(h(Viewer,{sessionId:'s',result,fileIndex:1}));
      assert.match(html,/aria-pressed="true">file-1/);
      assert.match(html,/逐条预测结果 · file-1/);
      assert.match(html,/搜索样品编号、行号或类别/);
      assert.match(html,/20.*50.*100/);
      if(task_type==='regression'){
        assert.match(html,/按原行顺序.*预测值从高到低.*预测值从低到高/);
        assert.doesNotMatch(html,/筛选预测类别/);
      }else{
        assert.match(html,/筛选预测类别/);
        assert.doesNotMatch(html,/预测值排序/);
      }
    }
  }
  const data={columns:['index','sample_id','prediction','response_1'],rows:[
    {index:0,sample_id:'001',prediction:0.123456789,response_1:null}]};
  const html=render(h(PredictionRows,{data}));
  assert.match(html,/样品编号.*预测值.*模型分数 · 1/);
  assert.match(html,/>001<.*>0.1234568<.*>—</);
  const card=await readFile('src/components/assistant/InferenceTaskCard.tsx','utf8');
  assert.ok(card.includes("result.task_type==='regression'?'回归预测':'分类预测'"));
  assert.match(card,/包含逐光谱预测值 CSV 与原始输出 NPZ。/);
  assert.match(card,/onSelect=\{onView\?row=>onView\(result,row.file_index\)/);
});
