import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import test from 'node:test';
import ts from 'typescript';

// update_api_schema.py --check ties this snapshot to the live Python model.
const schemas = JSON.parse(readFileSync('src-python/spectrumagent/api/openapi.json','utf8')).components.schemas;
const rust = readFileSync('src-tauri/src/agent_ui_action.rs','utf8').replaceAll('\r\n','\n');
const file = 'src/components/assistant/ui-actions.ts';
const program = ts.createProgram([file], {strict:true, noEmit:true});
const checker = program.getTypeChecker();
const source = program.getSourceFile(file);
const action = checker.getTypeAtLocation(source.statements.find(s => s.name?.text === 'UiAction'));
const variants = t => t.isUnion() ? t.types : [t];
const property = (t, name) => checker.getNonNullableType(checker.getTypeOfSymbolAtLocation(t.getProperty(name), source));
const snake = name => name.replace(/(?!^)[A-Z]/g, c => '_'+c).toLowerCase();
const schemaOf = ref => schemas[ref.split('/').at(-1)];

function rustBody(name) {
  const body = rust.split('pub enum '+name+' {')[1] ?? rust.split('pub struct '+name+' {')[1];
  assert.ok(body, name);
  return body.split(/\r?\n}/)[0];
}

function compareFields(label, schema, body, types, tag) {
  const fields = new Map([...body.matchAll(/(#\[serde\([^\]]+\)\]\s*)?(\w+):\s*([\w<>]+)/g)]
    .map(([,attr,name,type]) => [name,{type,optional:type.startsWith('Option<') || !!attr?.includes('default')}]));
  const keys = Object.keys(schema.properties).filter(k => k!==tag).sort();
  const required = schema.required?.filter(k => k!==tag) ?? [];
  assert.deepEqual([...fields.keys()].sort(), keys, label+' Rust fields');
  for (const type of types) {
    const names = type.getProperties().filter(p => p.name!==tag).map(p => p.name);
    assert.deepEqual(names.sort(), keys, label+' TS fields');
    for (const p of type.getProperties()) {
      // The UI supplies both defaults explicitly, even though the wire allows omission.
      const supplied = label==='sample_evaluation_submit' && ['minimum_valid','mapping'].includes(p.name);
      // Replacing a test table binds both fields. Creating a new draft forbids a revision.
      const csv = label==='csv_start_training';
      const replace = csv && !(type.getProperty('revision').flags & ts.SymbolFlags.Optional);
      if (csv && !replace && p.name==='revision') assert.ok(property(type,'revision').flags & ts.TypeFlags.Never);
      if (replace && p.name==='preset') assert.ok(property(type,'preset').flags & ts.TypeFlags.Never);
      const bound = replace && ['test_table_id','revision'].includes(p.name);
      assert.equal(!(p.flags & ts.SymbolFlags.Optional), supplied || bound || !!schema.required?.includes(p.name), label+'.'+p.name);
    }
  }
  for (const [name, field] of fields) {
    const key = label+'.'+name;
    assert.equal(!field.optional, required.includes(name), key+' Rust required');
    const spec = schema.properties[name];
    const values = spec.enum ?? spec.anyOf?.find(v => v.enum)?.enum;
    if (!values) continue;
    const enumName = field.type.replace(/^Option<(.+)>$/, '$1');
    const uppercase = rust.includes('#[serde(rename_all = "UPPERCASE")]\npub enum '+enumName);
    const members = rustBody(enumName).split(',').map(v=>v.trim()).filter(Boolean);
    assert.deepEqual(new Set(members.map(v => uppercase?v.toUpperCase():snake(v))), new Set(values), key+' Rust enum');
    const tsValues = types.flatMap(t => variants(property(t,name)).filter(v=>!(v.flags & ts.TypeFlags.Never)).map(v => v.value));
    assert.deepEqual(new Set(tsValues), new Set(values), key+' TS enum');
  }
}

function compareUnion(name, union, type) {
  const {mapping,propertyName:tag} = union.discriminator;
  const entries = [...rustBody(name).matchAll(/(\w+)\s*\{([^}]*)\}/g)];
  const rs = new Map(entries.map(([,kind,body]) => [snake(kind),body]));
  const groups = {};
  for (const t of variants(type)) {
    for (const k of variants(property(t,tag))) (groups[k.value] ??= []).push(t);
  }
  assert.deepEqual([...rs.keys()].sort(), Object.keys(mapping).sort(), name+' Rust variants');
  assert.deepEqual(Object.keys(groups).sort(), Object.keys(mapping).sort(), name+' TS variants');
  for (const [kind,ref] of Object.entries(mapping)) {
    compareFields(kind, schemaOf(ref), rs.get(kind), groups[kind], tag);
  }
  return groups;
}

test('desktop UI actions match Python for every variant, field and enum including nested inputs', () => {
  const actions = compareUnion('UiAction',schemas.ActionMessage.properties.ui_action,action);
  assert.deepEqual(actions.csv_start_training.map(t=>!!(t.getProperty('revision').flags & ts.SymbolFlags.Optional)).sort(), [false,true]);
  const adjust = actions.inference_adjust[0];
  const {quality, foreground} = schemas.InferenceAdjustment.properties;
  compareUnion('ForegroundAdjustment',foreground.anyOf.find(f=>f.discriminator),property(adjust,'foreground'));
  compareFields('quality',schemaOf(quality.anyOf.find(f=>f.$ref).$ref),rustBody('QualityAdjustment'),[property(adjust,'quality')]);
  const mapping = property(actions.sample_evaluation_submit[0],'mapping').getNumberIndexType();
  compareFields('mapping',schemaOf(schemas.SampleEvaluationSubmit.properties.mapping.items.$ref),rustBody('MappingRow'),[mapping]);
});
