import assert from 'node:assert/strict';
import test from 'node:test';
import { exportFilenames } from '../src/components/preprocess/export-types.ts';
import { preprocessClient } from '../src/components/preprocess/api.ts';

test('instance UI client binds manifest and downloads to export_id', async () => {
  const requests=[];
  const client=preprocessClient(async(command,{request})=>{
    requests.push({command,request});
    return request.op==='get_export'
      ?{export_id:'instance',scope:'full_cube',format:'envi',files:[{filename:'meta.json',bytes:12,sha256:'a'}]}
      :{saved:true,bytes:12};
  });
  const manifest=await client.getExport('instance');
  assert.deepEqual(exportFilenames(manifest),['meta.json','manifest.json']);
  await client.downloadExportInstance('instance','meta.json','C:\\out\\meta.json');
  assert.deepEqual(requests,[
    {command:'preprocess_forward',request:{op:'get_export',export_id:'instance'}},
    {command:'preprocess_forward',request:{op:'download_export_instance',export_id:'instance',filename:'meta.json',destination:'C:\\out\\meta.json'}},
  ]);
  assert.equal(requests.some(row=>'run_id' in row.request),false);
});

test('manifest files are closed and include the authoritative metadata and manifest', () => {
  const value={export_id:'instance',scope:'table',format:'npz',files:[
    {filename:'data.npz'},{filename:'meta.json'},{filename:'region_map.npz'},{filename:'meta.json'}]};
  assert.deepEqual(exportFilenames(value),['data.npz','meta.json','region_map.npz','manifest.json']);
  for(const filename of ['../data.npz','export_manifest.json','http://example.com','other.npz'])
    assert.throws(()=>exportFilenames({...value,files:[{filename}]}));
});

test('old run download remains a separate read operation', async () => {
  const requests=[];
  const client=preprocessClient(async(_,value)=>{requests.push(value.request);return {saved:true,bytes:1};});
  await client.downloadExport('old-run','export_manifest.json','C:\\out\\old.json');
  assert.deepEqual(requests,[{op:'download_export',run_id:'old-run',filename:'export_manifest.json',destination:'C:\\out\\old.json'}]);
});
