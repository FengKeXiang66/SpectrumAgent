import assert from 'node:assert/strict';
import {createHash} from 'node:crypto';
import {readFileSync} from 'node:fs';
import test from 'node:test';

const root=new URL('../',import.meta.url);
const fixture=new URL('tests/fixtures/csv-v3/',root);
const read=name=>readFileSync(new URL(name,fixture),'utf8');
const manifest=JSON.parse(read('manifest.json'));

// Independent small RFC-style CSV decoder for fixture assertions only.
function records(text){
  const rows=[];let row=[],cell='',quoted=false;
  for(let i=0;i<text.length;i++){
    const c=text[i];
    if(c==='"'){
      if(quoted&&text[i+1]==='"'){cell+='"';i++;}else quoted=!quoted;
    }else if(c===','&&!quoted){row.push(cell);cell='';}
    else if(c==='\n'&&!quoted){row.push(cell);rows.push(row);row=[];cell='';}
    else cell+=c;
  }
  assert.equal(quoted,false);assert.equal(cell,'');assert.deepEqual(row,[]);
  return rows;
}

test('v3 shared CSV fields, typed values and Unicode are independently readable',()=>{
  const prefix=['row_id','source_id','region_id','sample_id','batch_id','group_id','row','col','y'];
  for(const entry of manifest.cases){
    const raw=read(entry.csv),expected=JSON.parse(read(entry.expected)),meta=JSON.parse(read(entry.metadata));
    const rows=records(raw);
    assert(!raw.includes('\r')&&!raw.startsWith('\ufeff'));
    assert.deepEqual(rows[0],[...prefix,...expected.feature_columns]);
    assert.equal(createHash('sha256').update(raw,'utf8').digest('hex'),expected.csv_sha256);
    assert.equal(rows.length-1,expected.X.length);
    rows.slice(1).forEach((row,i)=>{
      assert.deepEqual(row.slice(0,9),prefix.map(k=>expected.row_info[i][k]===null?'':String(expected.row_info[i][k])));
      assert.deepEqual(row.slice(9),expected.X[i]);
      if(/^(u?int)/.test(expected.storage_dtype)){
        row.slice(9).forEach((value,j)=>assert.equal(BigInt(value),BigInt(expected.X[i][j])));
      }
      assert.equal(row[4]===''?null:row[4],meta.rows.batch_ids[i]);
    });
  }
  const large=records(read('uint64.csv'))[1][10];
  assert.equal(BigInt(large),18446744073709551615n);
  assert.notEqual(BigInt(Number(large)),BigInt(large));
  assert.equal(records(read('class-missing.csv'))[1][8],'NaN');
  assert.equal(records(read('class-missing.csv'))[2][8],'');
  assert.equal(records(read('class-missing.csv'))[3][8],'unknown');
});

test('v3 schema is independent and preserves explicit nulls and closed declarations',()=>{
  const schema=JSON.parse(readFileSync(new URL('docs/contracts/schema_v3.schema.json',root),'utf8'));
  assert.deepEqual(schema.properties.schema_version,{const:3,title:'Schema Version',type:'integer'});
  assert.equal(schema.properties.kind.const,'data_model_v3');
  assert.equal(schema.additionalProperties,false);
  assert(schema.required.includes('protocol_ref')&&schema.required.includes('parents'));
  assert(schema.$defs.RowAlignment.required.includes('batch_ids'));
  assert(schema.$defs.RowAlignment.properties.grouping_basis.enum.includes('batch'));
  assert.equal(schema.$defs.ParentV2.properties.schema_version.const,2);
  assert.equal(schema.$defs.ParentV3.properties.schema_version.const,3);
  assert.equal(schema.$defs.LegacyParent.properties.schema_version.type,'null');
  for(const def of Object.values(schema.$defs)){
    if(def.type==='object'&&def.properties){
      assert.equal(def.additionalProperties,false);
      assert.deepEqual([...def.required].sort(),Object.keys(def.properties).sort());
    }
  }
});
