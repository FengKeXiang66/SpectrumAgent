import assert from 'node:assert/strict';
import {createHash} from 'node:crypto';
import {existsSync, readFileSync} from 'node:fs';
import {spawnSync} from 'node:child_process';
import {fileURLToPath} from 'node:url';
import path from 'node:path';
import test from 'node:test';

const root = fileURLToPath(new URL('../', import.meta.url));
const schema = JSON.parse(readFileSync(new URL('../docs/contracts/schema_v2.schema.json', import.meta.url), 'utf8'));
const defs = schema.$defs;
const localPython = process.platform === 'win32' ? path.join(root, '.venv/Scripts/python.exe') : path.join(root, '.venv/bin/python');
const python = process.env.SPECTRUMAGENT_TEST_PYTHON || (existsSync(localPython) ? localPython : process.platform === 'win32' ? 'python' : 'python3');

function runPython(source, input) {
  const result = spawnSync(python, ['-X', 'utf8', '-B', '-c', `import sys,json\nsys.path.insert(0,'src-python')\n${source}`],
    {cwd:root,input:JSON.stringify(input),encoding:'utf8'});
  assert.equal(result.status,0,result.stderr);
  return JSON.parse(result.stdout);
}

// Independent protocol encoder for finite JSON test vectors, not a product adapter.
function decimal(value) {
  assert(Number.isFinite(value));
  if (Number.isInteger(value)) assert(Math.abs(value)<=Number.MAX_SAFE_INTEGER);
  if (Object.is(value,-0)) return '0';
  const text=String(value);
  if (!/[eE]/.test(text)) return text;
  const [coefficient,exp]=text.toLowerCase().split('e');
  const sign=coefficient.startsWith('-')?'-':'';
  const bare=sign?coefficient.slice(1):coefficient;
  const [whole,fraction='']=bare.split('.');
  const digits=whole+fraction;
  const point=whole.length+Number(exp);
  if(point<=0)return sign+'0.'+'0'.repeat(-point)+digits;
  if(point>=digits.length)return sign+digits+'0'.repeat(point-digits.length);
  return sign+digits.slice(0,point)+'.'+digits.slice(point);
}

function canonical(value) {
  if(value===null)return 'null';
  if(typeof value==='boolean')return String(value);
  if(typeof value==='number')return decimal(value);
  if(typeof value==='string')return JSON.stringify(value.normalize('NFC'));
  if(Array.isArray(value))return '['+value.map(canonical).join(',')+']';
  const names=Object.keys(value).map(key=>[key,key.normalize('NFC')]);
  assert.equal(new Set(names.map(([,name])=>name)).size,names.length);
  names.sort((a,b)=>Buffer.compare(Buffer.from(a[1]),Buffer.from(b[1])));
  return '{'+names.map(([key,name])=>canonical(name)+':'+canonical(value[key])).join(',')+'}';
}
const hash=value=>createHash('sha256').update(canonical(value),'utf8').digest('hex');

test('published schema exposes strict data, actions and declaration-only checks',()=>{
  assert.equal(schema.$id,'urn:spectrumagent:contracts:v2');
  assert.equal(schema.discriminator.propertyName,'kind');
  assert.equal(schema.oneOf.length,9);
  for(const definition of Object.values(defs)) {
    if(definition.type==='object')assert.equal(definition.additionalProperties,false);
  }
  for(const name of ['identity','matrix','targets','rows','spatial','axis','values','processing','fitting','missing','export']) {
    assert(defs.DataModelV2.required.includes(name));
  }
  assert.deepEqual(defs.Axis.properties.axis_kind.enum,['wavelength','component','feature','unknown']);
  assert.deepEqual(defs.ValueSemantics.properties.stage.enum,['raw_dn','reflectance','absorbance','preprocessed','unknown']);
  assert.deepEqual(defs.ExportRecord.properties.container.enum,['csv','npz','mat','envi']);
  assert(defs.PlanVariant.required.includes('baseline'));
  assert.equal(defs.PlanVariant.properties.baseline.type,'boolean');
  assert(!Object.hasOwn(defs.PlanVariant.properties.steps,'minItems'));
  assert.equal(defs.AddToPlan.properties.steps.minItems,1);
  assert.equal(defs.B01.properties.fit_state.const,'not_required');
  assert.equal(defs.B01.properties.fitted_state_sha256.type,'null');
  assert.equal(defs.B01.properties.fitted_state_ref.type,'null');
  assert.deepEqual(defs.RegionMap.required,['kind','array_ref','region_index']);
  assert.deepEqual(defs.RegionIndexEntry.required,['source_id','region_id']);
  assert.equal(defs.RegionMap.properties.region_index.items.$ref,'#/$defs/RegionIndexEntry');
  for(const field of ['row_missing_storage','row_missing_counts','rows_with_missing','max_row_missing',
    'row_missing_ref','row_missing_sha256'])assert(defs.MissingStatistics.required.includes(field));
  assert.deepEqual(defs.MissingStatistics.properties.row_missing_storage.anyOf,
    [{enum:['embedded','sidecar','summary_only'],type:'string'},{type:'null'}]);
  for(const field of ['rows_with_missing','max_row_missing']) {
    assert.equal(defs.MissingStatistics.properties[field].anyOf[0].type,'integer');
    assert.equal(defs.MissingStatistics.properties[field].anyOf[0].minimum,0);
    assert.equal(defs.MissingStatistics.properties[field].anyOf[1].type,'null');
  }
  for(const name of ['AddToPlan','ExecuteOnce','ComparePlans']) {
    for(const key of ['card_id','idempotency_key','plan_id','plan_revision','inputs'])assert(defs[name].required.includes(key));
    for(const forbidden of ['tool','tool_name','handler','server_project_id'])assert(!Object.hasOwn(defs[name].properties,forbidden));
  }
  for(const forbidden of ['source_id','source_table_id','data_fingerprint'])assert(!Object.hasOwn(defs.PredictionCompatibility.properties,forbidden));
});

test('schema artifact matches current Python export without modifying the artifact',()=>{
  const actual=runPython('from spectrumagent.contracts import export_schema\nprint(json.dumps(export_schema()))',null);
  assert.deepEqual(schema,actual);
});

test('canonical fingerprints agree across Python and Node independently of object insertion order',()=>{
  const vectors=[{b:2,a:1},{a:1.0,b:2.0},{label:'e\u0301',zero:-0,small:1e-7},
    {'\u{10000}':2,'\ue000':1,nested:{z:[true,null,'中文'],a:0.5}}];
  const fromPython=runPython('from spectrumagent.contracts import canonical_json,fingerprint\nvalues=json.load(sys.stdin)\nprint(json.dumps([[canonical_json(v),fingerprint(v)] for v in values]))',vectors);
  assert.deepEqual(fromPython,vectors.map(value=>[canonical(value),hash(value)]));
  assert.equal(hash(vectors[0]),'43258cff783fe7036d8a43033f830adfc60ec037382473548ac742b888292777');
  assert.equal(hash(vectors[0]),hash(vectors[1]));
});

test('region policy retains order, clears erase/uncertain and scopes region keys by source',()=>{
  const properties=defs.RegionMapPolicy.properties;
  assert.equal(properties.unknown_value.const,-1);
  assert.equal(properties.changes_label_map.const,false);
  assert.equal(properties.changes_raster_rule_version.const,false);
  assert.equal(properties.order.const,'document_regions');
  const replay=(source,events)=>{
    const cells=[-1,-1,-1],keys=[];
    for(const [op,region,columns] of events) {
      if(op==='add')keys.push([source,region]);
      for(const col of columns)cells[col]=op==='add'?keys.length-1:-1;
    }
    return {cells,keys};
  };
  const events=[['add','r-0001',[0,1]],['add','r-0002',[1,2]],['erase','r-0003',[1]],
    ['uncertain','r-0004',[2]],['add','r-0005',[1]]];
  assert.deepEqual(replay('A',events),{cells:[0,2,-1],keys:[['A','r-0001'],['A','r-0002'],['A','r-0005']]});
  assert.deepEqual(replay('A',[events[0],events[1],events[4],events[3],events[2]]).cells,[0,-1,-1]);
  assert.notDeepEqual(replay('A',events).keys[0],replay('B',events).keys[0]);
});

test('wire action tampering, stale snapshots and expiry use Python contract validation',()=>{
  const results=runPython(`
from spectrumagent.contracts.schema_v2 import ExecuteOnce,SubmissionCheck
from pydantic import ValidationError
action={'kind':'operator_execute_once','card_id':'card-A','idempotency_key':'op-00000001',
 'plan_id':'plan-A','plan_revision':2,'inputs':[{'resource_id':'table-A','snapshot_id':'snapshot-A','data_fingerprint':'a'*64}],
 'variant':{'variant_id':'A','baseline':False,'recipe_version_id':None,'steps':[{'operation':{'canonical_id':'snv','adapter':'experiments','implementation_version':'1'},
 'params':{'ddof':1},'fit_state':'not_required','fitted_state_sha256':None,'fitted_state_ref':None}]}}
parsed=ExecuteOnce.model_validate(action)
digest=parsed.intent_sha256()
base={'kind':'operator_submission_check','action':action,'card':{'kind':'operator_action_card','project_id':'p','session_id':'s',
 'card_id':'card-A','idempotency_key':'op-00000001','intent_sha256':digest,'issued_at_ms':1000,'expires_at_ms':2000},
 'server_project_id':'p','server_session_id':'s','current_intent_sha256':digest,'now_ms':1500,'prior':None}
import copy
out=[]
for change in ('none','expired','stale','foreign','extra','replay'):
 body=copy.deepcopy(base)
 if change=='expired':body['now_ms']=2000
 if change=='stale':body['action']['inputs'][0]['data_fingerprint']='f'*64
 if change=='foreign':body['server_session_id']='other'
 if change=='extra':body['action']['handler']='arbitrary.call'
 if change=='replay':body['prior']={'idempotency_key':'op-00000001','intent_sha256':digest,'receipt_id':'r','task_id':'t'}
 try:out.append(SubmissionCheck.model_validate(body).disposition)
 except ValidationError as e:
  out.append(str(e))
print(json.dumps(out))`,null);
  assert.equal(results[0],'new');
  assert.match(results[1],/ACTION_EXPIRED/);
  assert.match(results[2],/ACTION_STALE/);
  assert.match(results[3],/ACTION_SCOPE_MISMATCH/);
  assert.match(results[4],/Extra inputs are not permitted/);
  assert.equal(results[5],'replay');
});

test('original vs SNV comparison and baseline execution preserve the wire contract',()=>{
  const results=runPython(`
from spectrumagent.contracts.schema_v2 import ComparePlans,ExecuteOnce
from pydantic import ValidationError
base={'card_id':'card-A','idempotency_key':'op-00000001','plan_id':'plan-A','plan_revision':2,
 'inputs':[{'resource_id':'table-A','snapshot_id':'snapshot-A','data_fingerprint':'a'*64}]}
original={'variant_id':'original','baseline':True,'recipe_version_id':None,'steps':[]}
snv={'variant_id':'snv','baseline':False,'recipe_version_id':None,'steps':[
 {'operation':{'canonical_id':'spectral.snv','adapter':'experiments.pipeline','implementation_version':'1'},
 'params':{'ddof':1},'fit_state':'not_required','fitted_state_sha256':None,'fitted_state_ref':None}]}
comparison=ComparePlans.model_validate_json(json.dumps({**base,'kind':'operator_compare_plans',
 'variants':[original,snv],'split_id':None,'seed':42}))
execution=ExecuteOnce.model_validate_json(json.dumps({**base,'kind':'operator_execute_once','variant':original}))
out={'baselines':[v.baseline for v in comparison.variants],
 'steps':[len(v.steps) for v in comparison.variants], 'execute_baseline':execution.variant.baseline,
 'same_inputs':comparison.inputs==execution.inputs,'rejected':[]}
for variant in ({**original,'steps':snv['steps']},{**original,'recipe_version_id':'recipe-A'},
                {**original,'baseline':False},{**original,'baseline':'true'}):
 try:ExecuteOnce.model_validate_json(json.dumps({**base,'kind':'operator_execute_once','variant':variant}))
 except ValidationError:out['rejected'].append(True)
 else:out['rejected'].append(False)
print(json.dumps(out))`,null);
  assert.deepEqual(results,{baselines:[true,false],steps:[0,1],execute_baseline:true,same_inputs:true,
    rejected:[true,true,true,true]});
});
