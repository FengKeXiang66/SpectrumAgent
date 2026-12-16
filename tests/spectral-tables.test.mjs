import assert from 'node:assert/strict';
import test from 'node:test';
import {createElement} from 'react';
import {renderToStaticMarkup} from 'react-dom/server';
import {createServer} from 'vite';

test('CSV entry supports explicit stages and column roles without an annotation requirement',async()=>{
  const server=await createServer({server:{middlewareMode:true,watch:null,hmr:false},appType:'custom'});
  try{
    const {default:Panel,csvImportBody,parseWavelengthHeaders}=await server.ssrLoadModule('/src/components/assistant/SpectralTablesPanel.tsx');
    const session={enabled:true,loading:false,content:'',records:[],workspace:{},state:{busy:false,entries:[]},currentEpoch:()=>1,isCurrentEpoch:()=>true};
    const html=renderToStaticMarkup(createElement(Panel,{session}));
    assert.match(html,/<section class="spectral-tables"><h3>项目光谱表（0）/);
    assert.match(html,/当前项目暂无光谱表.*<details><summary>高级／离线手动导入 CSV/s);
    assert.match(html,/导入、查看或下载/);assert.match(html,/导入光谱表/);
    const preview={sha256:'a'.repeat(64)};
    assert.throws(()=>csvImportBody(preview,'E:\\data.csv','utf-8-sig','test',['1000','1010'],'target','sample_id','','nm',''),/数据阶段/);
    const choices={client_request_id:'00000000-0000-0000-0000-000000000001',axis_kind:'unknown',dtype:'uint64',target_kind:'classification',target_dtype:'utf8',batch_column:'',ordinary:false};
    assert.throws(()=>csvImportBody(preview,'E:\\data.csv','utf-8-sig','test',['a','b'],'','','raw_dn','nm','',{...choices,axis_kind:''}),/轴语义/);
    const body=csvImportBody(preview,'E:\\data.csv','utf-8-sig','test',['a','b'],'target','sample_id','preprocessed','nm','',choices);
    assert.equal(body.mapping.values.stage,'preprocessed');assert.equal(body.mapping.target_column,'target');assert.equal(body.mapping.sample_column,'sample_id');
    assert.equal(body.mapping.axis.axis_kind,'unknown');assert.equal(body.mapping.axis.wavelengths,null);
    assert.equal(body.ordinary_without_complete_batches,null);assert.equal(body.client_request_id,choices.client_request_id);
    assert.throws(()=>csvImportBody(preview,'E:\\data.csv','utf-8-sig','test',['a','b'],'','','raw_dn','nm','1000',{...choices,axis_kind:'wavelength'}),/逐一对应/);
    assert.deepEqual(csvImportBody(preview,'E:\\data.csv','utf-8-sig','test',['a','b'],'','','raw_dn','nm','1000,1010',{...choices,axis_kind:'wavelength',ordinary:true}).mapping.axis.wavelengths,[1000,1010]);
    assert.throws(()=>csvImportBody(preview,'E:\\data.csv','utf-8-sig','test',['a','b'],'','','raw_dn','','1000,1010',{...choices,axis_kind:'wavelength'}),/波长单位/);
    assert.throws(()=>csvImportBody(preview,'E:\\data.csv','utf-8-sig','test',['a','b'],'target','','raw_dn','nm','',{...choices,target_dtype:''}),/目标类型.*目标值编码/);
    assert.deepEqual(parseWavelengthHeaders(['374.14','376.18','4.0e2']),[374.14,376.18,400]);
    for(const bad of ['band_1','f000001','Infinity','1e999','0','-2','1010 nm','1010\n']){
      assert.throws(()=>parseWavelengthHeaders(['374.14',bad]),/列名.*有限的正数/);
    }
    for(const columns of [['376.18','374.14'],['376.18','376.18']]){
      assert.throws(()=>parseWavelengthHeaders(columns),/严格递增/);
    }
    assert.throws(()=>parseWavelengthHeaders(['374.14']),/至少选择两列/);
    assert.doesNotMatch(html,/七步流程/);assert.match(html,/每行是一条观测/);

  }finally{await server.close();}
});
