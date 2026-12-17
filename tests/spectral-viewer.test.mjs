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
  const card={spec:{name:'test',method:'stride'},status:'succeeded',table_id:'t',shape:[3,2],classes:[]};
  assert.match(render(h(Sampling,{card,onViewer:assert.fail})),/查看提取数据/);
  const panel=await readFile('src/components/assistant/SpectralTablesPanel.tsx','utf8');
  assert.match(panel,/onViewTable\(selected.id,selected.name\).*在查看器中浏览/);
});
