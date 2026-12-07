import assert from 'node:assert/strict';
import test from 'node:test';
import {createElement} from 'react';
import {renderToStaticMarkup} from 'react-dom/server';
import {createServer} from 'vite';

test('CSV entry supports explicit stages and column roles without an annotation requirement',async()=>{
  const server=await createServer({server:{middlewareMode:true,watch:null,hmr:false},appType:'custom'});
  try{
    const {default:Panel,csvImportBody}=await server.ssrLoadModule('/src/components/assistant/SpectralTablesPanel.tsx');
    const session={enabled:true,loading:false,state:{busy:false,entries:[]},currentEpoch:()=>1,isCurrentEpoch:()=>true};
    const html=renderToStaticMarkup(createElement(Panel,{session}));
    assert.match(html,/CSV 光谱表/);assert.match(html,/分类／回归建模/);assert.match(html,/无需进入图像标注/);
    const preview={sha256:'a'.repeat(64)};
    assert.throws(()=>csvImportBody(preview,'E:\\data.csv','utf-8-sig','test',['1000','1010'],'target','sample_id','','nm',''),/数据阶段/);
    const body=csvImportBody(preview,'E:\\data.csv','utf-8-sig','test',['1000','1010'],'target','sample_id','preprocessed','nm','');
    assert.equal(body.stage,'preprocessed');assert.equal(body.target_column,'target');assert.equal(body.sample_column,'sample_id');
    assert.throws(()=>csvImportBody(preview,'E:\\data.csv','utf-8-sig','test',['a','b'],'','','raw_dn','nm','1000'),/逐一对应/);
    assert.deepEqual(csvImportBody(preview,'E:\\data.csv','utf-8-sig','test',['a','b'],'','','raw_dn','nm','1000, 1010').wavelengths_nm,[1000,1010]);
  }finally{await server.close();}
});
