"""Read-only shared oracles and strict v3/CSV contracts. No business services."""
import copy
import hashlib
import json
import math
from pathlib import Path
import sys

import pytest
from pydantic import ValidationError

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT/'src-python'))
from spectrumagent.contracts import schema_v2 as v2
from spectrumagent.contracts import schema_v3 as c
from spectrumagent.contracts.csv_v3 import decode_csv, encode_csv, missing_statistics, number_text, parse_number
from spectrumagent.contracts.versions import parse_data_document

FIXTURES = ROOT/'tests/fixtures/csv-v3'
CASES = json.loads((FIXTURES/'manifest.json').read_text('utf-8'))['cases']


def body(name='pixels'):
    return json.loads((FIXTURES/(name+'.meta.json')).read_text('utf-8'))


def seal(value):
    value['identity']['data_fingerprint'] = c.dataset_fingerprint(value)
    return value


def change(value, path, replacement):
    result = copy.deepcopy(value)
    obj = result
    for key in path[:-1]:
        obj = obj[key]
    obj[path[-1]] = replacement
    return result


def independent_number(text, dtype):
    return int(text) if dtype.startswith(('int', 'uint')) else float(text)


def assert_number(actual, expected):
    assert type(actual) is type(expected)
    if type(expected) is float and math.isnan(expected):
        assert math.isnan(actual)
    else:
        assert actual == expected
        if type(expected) is float and expected == 0:
            assert math.copysign(1, actual) == math.copysign(1, expected)


@pytest.mark.parametrize('case', CASES, ids=lambda case: case['name'])
def test_static_shared_oracles(case):
    raw = (FIXTURES/case['csv']).read_bytes()
    meta = json.loads((FIXTURES/case['metadata']).read_text('utf-8'))
    expected = json.loads((FIXTURES/case['expected']).read_text('utf-8'))
    doc = parse_data_document(meta)
    assert isinstance(doc, c.DataModelV3)
    assert parse_data_document(json.dumps(meta)).model_dump() == meta
    table = decode_csv(raw, doc)
    assert hashlib.sha256(raw).hexdigest() == expected['csv_sha256']
    assert doc.csv.feature_columns == expected['feature_columns']
    assert len(table.X) == len(expected['X'])
    for actual, oracle in zip(table.X, expected['X']):
        assert len(actual) == len(oracle)
        for a, e in zip(actual, oracle):
            assert_number(a, independent_number(e, expected['storage_dtype']))
    y = [None if value is None else value if expected['target_dtype']=='utf8' else int(value) if expected['target_dtype']=='integer' else float(value) for value in expected['y']]
    for a, e in zip(table.y, y):
        assert_number(a, e)
    for i, (actual, oracle) in enumerate(zip(table.row_info, expected['row_info'])):
        oracle['y'] = y[i]
        assert actual == oracle
    assert len(table.row_info) == len(expected['row_info'])
    assert doc.missing.model_dump() == expected['missing']
    assert [s.model_dump() if s else None for s in doc.support] == expected['support']
    assert (doc.extraction.method if doc.extraction else None) == expected['method']
    assert encode_csv(table.X, table.y, matrix=doc.matrix, targets=doc.targets, rows=doc.rows, spatial=doc.spatial) == raw


def test_schema_script_check_never_writes(monkeypatch, tmp_path):
    from scripts import update_contract_v3_schema as script

    monkeypatch.setattr(script, 'ROOT', tmp_path)
    target = tmp_path / 'docs/contracts/schema_v3.schema.json'
    target.parent.mkdir(parents=True)
    monkeypatch.setattr(sys, 'argv', ['schema', '--check'])
    with pytest.raises(SystemExit):
        script.main()
    assert not target.exists()
    for data in (b'{}', (ROOT / 'docs/contracts/schema_v3.schema.json').read_bytes()):
        target.write_bytes(data)
        before = target.stat().st_mtime_ns
        if data == b'{}':
            with pytest.raises(SystemExit):
                script.main()
        else:
            script.main()
        assert (target.read_bytes(), target.stat().st_mtime_ns) == (data, before)


def test_schema_readonly(monkeypatch):
    schema_path = ROOT/'docs/contracts/schema_v3.schema.json'
    before = (schema_path.read_bytes(), schema_path.stat().st_mtime_ns)
    def deny(*args, **kwargs):
        pytest.fail('Tests must not update schemas or fixture expectations')
    monkeypatch.setattr(Path, 'write_text', deny)
    monkeypatch.setattr(Path, 'write_bytes', deny)
    schema = c.export_schema()
    assert json.loads(before[0]) == schema
    assert schema['properties']['schema_version'] == {'const': 3, 'title': 'Schema Version', 'type': 'integer'}
    assert schema['additionalProperties'] is False
    for name, definition in schema['$defs'].items():
        if definition.get('type') == 'object' and 'properties' in definition:
            assert definition['additionalProperties'] is False, name
            assert set(definition['required']) == set(definition['properties']), name
    assert (schema_path.read_bytes(), schema_path.stat().st_mtime_ns) == before


@pytest.mark.parametrize('field', list(c.DataModelV3.model_fields))
def test_all_root_fields_required(field):
    value = body();del value[field]
    with pytest.raises((ValidationError, ValueError)):
        c.DataModelV3.model_validate(value)


@pytest.mark.parametrize('path', [[],['identity'],['matrix'],['targets'],['rows'],['spatial'],['axis'],['values'],['processing'],['fitting'],['missing'],['csv'],['batch_declaration'],['extraction'],['extraction','params'],['sources',0],['support',0]])
def test_extra_fields_forbidden(path):
    value=body();obj=value
    for key in path:obj=obj[key]
    obj['handler']='arbitrary'
    with pytest.raises((ValidationError,ValueError)):
        c.DataModelV3.model_validate(seal(value))


@pytest.mark.parametrize('version', [True,False,3.0,'3',None,1,4])
def test_version_strict_dispatch(version):
    value=body();value['schema_version']=version
    with pytest.raises((ValidationError,ValueError)):
        parse_data_document(value)
    with pytest.raises((ValidationError,ValueError)):
        parse_data_document(json.dumps(value))


@pytest.mark.parametrize('kind', ['data_model_v2','operator_execute_once','cube','unknown'])
def test_kind_version_mismatch(kind):
    value=body();value['kind']=kind
    with pytest.raises(ValueError,match='KIND_VERSION'):
        parse_data_document(value)


def test_dispatch_does_not_adapt_actions_or_legacy_files():
    for value in [{'kind':'operator_execute_once','schema_version':3}, {'kind':'data_model_v1','schema_version':1}, []]:
        with pytest.raises(ValueError):parse_data_document(value)
    with pytest.raises(ValueError,match='DUPLICATE_KEY'):
        parse_data_document('{"schema_version":3,"schema_version":2}')
    with pytest.raises(ValueError,match='NONFINITE_JSON'):
        parse_data_document('{"x":NaN}')


INVALID = [
 ('pixels',['rows','batch_ids'],['B1']),('pixels',['rows','batch_ids'],['unknown','B2']),
 ('pixels',['rows','row_ids'],['p-A','p-A']),('pixels',['rows','group_ids'],['source:image-A','source:image-A']),
 ('pixels',['rows','grouping_scope_id'],None),('pixels',['rows','sample_ids'],['fake-sample',None]),
 ('pixels',['spatial','coordinate_base'],1),('pixels',['spatial','rows'],[-1,2]),('pixels',['spatial','cols'],[3,2]),
 ('pixels',['axis','feature_count'],3),('pixels',['csv','feature_columns'],['f000002','f000001']),
 ('pixels',['matrix','shape'],[2,2,2]),('pixels',['matrix','storage_dtype'],'float64'),
 ('pixels',['support',0,'original_pixels'],10),('pixels',['support',0,'participating_pixels'],2),
 ('pixels',['sources',0,'feature_count'],3),('pixels',['sources',0,'raster_rule_version'],True),
 ('pixels',['extraction','params','coordinates'],[{'source_id':'image-A','row':0,'col':0}]*2),
 ('pixels',['extraction','params','coordinates',0,'col'],1),
 ('stride',['extraction','params','origin_row'],1),('stride',['extraction','params','step'],0),
 ('stride',['spatial','rows'],[1,0,2,2]),('stride',['extraction','params','grid_scope'],'roi_bbox'),
 ('means',['spatial','rows'],[0,None]),('means',['spatial','cols'],[0,None]),
 ('means',['matrix','value_origin'],'source'),('means',['matrix','precision'],'preserve'),
 ('means',['support',0,'participating_pixels'],8),('means',['batch_declaration','ordinary_without_complete_batches_confirmed'],False),
 ('medians',['extraction','params','statistic'],'median_of_chunk_medians'),
 ('eroded',['extraction','params','radius'],0),('eroded',['extraction','params','iterations'],2),
 ('eroded',['extraction','params','structure'],'disk'),('eroded',['extraction','params','insufficient_policy'],'fallback_mean'),
 ('eroded',['extraction','params','minimum_retained_pixels'],2),('eroded',['support',0,'filtered_pixels'],0),
 ('eroded',['extraction','params','quality_filter'],{'mode':'enabled','rules':[],'combination':'all'}),
 ('eroded',['extraction','params','quality_filter'],{'mode':'enabled','rules':[{'kind':'band_range','band_index':2,'minimum':0,'maximum':1}],'combination':'all'}),
 ('components',['parents'],[]),('components',['parents',0,'schema_version'],3),('components',['parents',0,'project_id'],'other-project'),
 ('components',['protocol_ref','sha256'],'bad'),('components',['protocol_ref','protocol_version'],0),
 ('legacy-parent',['parents',0,'snapshot_id'],'invented-snapshot'),
 ('nonfinite',['missing','infinity_count'],0), # Metadata cannot know the bytes: decode below rejects this case.
]


@pytest.mark.parametrize('name,path,replacement', INVALID[:-1])
def test_cross_field_invalid(name,path,replacement):
    value=change(body(name),path,replacement)
    with pytest.raises((ValidationError,ValueError)):
        c.DataModelV3.model_validate(seal(value))


def test_metadata_declarations_are_not_array_or_file_verification():
    value=seal(change(body('nonfinite'),['missing','infinity_count'],0))
    c.DataModelV3.model_validate(value) # Structurally possible declaration.
    with pytest.raises(ValueError,match='MISSING_STATISTICS_MISMATCH'):
        decode_csv((FIXTURES/'nonfinite.csv').read_bytes(),value)


def test_batch_scope_is_pure_and_selected_rows_only():
    doc=c.DataModelV3.model_validate(body('nonfinite'))
    assert c.require_complete_batches(doc,['nf-1','nf-3'])=={'nf-1':'B1','nf-3':'B2'}
    for rows in [[],['nf-2'],['nf-1','nf-2'],['nf-1','nf-1'],['absent']]:
        with pytest.raises(ValueError,match='INCOMPLETE'):c.require_complete_batches(doc,rows)
    for basis,ids in [('source',['image-A','image-B']),('batch',['B1','B2'])]:
        value=body();value['rows'].update(grouping_basis=basis,group_ids=[basis+':'+i for i in ids])
        c.DataModelV3.model_validate(seal(value))
    assert body('medians')['rows']['grouping_basis']=='sample'


def test_protocol_integrity_and_parent_reference():
    doc=c.DataModelV3.model_validate(body('components'))
    protocol=json.loads((FIXTURES/'protocol.json').read_text('utf-8'))
    c.verify_protocol_reference(doc.protocol_ref,protocol)
    for field,value in [('protocol_id','other'),('protocol_version',True),('test_batches',['B1'])]:
        with pytest.raises(ValueError):c.verify_protocol_reference(doc.protocol_ref,{**protocol,field:value})
    assert [p.schema_version for p in doc.parents]==[2,3]
    value=body('components');value['parents'].append(copy.deepcopy(value['parents'][0]))
    with pytest.raises(ValueError,match='PARENT_REFERENCE'):c.DataModelV3.model_validate(seal(value))
    original=body();updated=copy.deepcopy(original);updated['rows']['batch_ids'][0]='revised-batch'
    updated['batch_declaration']['revision']=2
    assert c.dataset_fingerprint(original)!=c.dataset_fingerprint(updated)
    assert original==body() # No mutation or in-place version upgrade.


@pytest.mark.parametrize('case', CASES, ids=lambda case: case['name'])
def test_batch_declaration_content(case):
    doc=c.DataModelV3.model_validate(body(case['name']))
    evidence=json.loads((FIXTURES/(case['name']+'.batch.json')).read_text('utf-8'))
    c.verify_batch_declaration(doc,evidence)
    for field,value in [('revision',True),('batch_ids',['inferred-from-folder']*len(doc.rows.row_ids)),('declaration_source','directory_name')]:
        with pytest.raises(ValueError,match='BATCH_DECLARATION'):c.verify_batch_declaration(doc,{**evidence,field:value})


def test_quality_enabled_is_explicit_and_closed():
    value=body('eroded');value['extraction']['params']['quality_filter']={'mode':'enabled','rules':[{'kind':'finite_spectrum'},{'kind':'band_range','band_index':0,'minimum':0,'maximum':1000}],'combination':'all'}
    c.DataModelV3.model_validate(seal(value))
    bad=change(value,['extraction','params','quality_filter','rules',1,'minimum'],2000)
    with pytest.raises(ValueError,match='QUALITY_RANGE'):c.DataModelV3.model_validate(seal(bad))


@pytest.mark.parametrize('dtype,text', [('uint64','18446744073709551615'),('int64','-9223372036854775808'),('float64','-0.0'),('float64','1e-300'),('float32','0.10000000149011612')])
def test_precision_roundtrip(dtype,text):
    value=parse_number(text,dtype)
    assert number_text(value,dtype)==text


@pytest.mark.parametrize('dtype,text', [('uint64','18446744073709551616'),('int64','9223372036854775808'),('uint64','9007199254740993.0'),('uint8','-1'),('float32','0.1'),('float64','nan'),('float64','Infinity'),('float64','1e309'),('float64','1'),('int64','01')])
def test_invalid_numeric_text(dtype,text):
    with pytest.raises(ValueError):parse_number(text,dtype)


@pytest.mark.parametrize('dtype,value', [('uint64',9007199254740992.0),('int64',True),('float64',9007199254740993),('float32',0.1)])
def test_encoder_never_silently_casts(dtype,value):
    with pytest.raises(ValueError):number_text(value,dtype)


@pytest.mark.parametrize('mutate', [
    lambda b:b.replace(b'row_id,source_id',b'source_id,row_id'),
    lambda b:b.replace(b'f000001,f000002',b'f000002,f000001'),
    lambda b:b.replace(b'p-A,image-A',b'p-X,image-A'),
    lambda b:b.replace(b',0,0,0,1,10',b',0,0,0,NaN,10'),
    lambda b:b.replace(b'\n',b'\r\n'),lambda b:b'\xef\xbb\xbf'+b,
    lambda b:b.rstrip(b'\n'),lambda b:b+b'\n',lambda b:b.replace(b'1,10',b'01,10'),
])
def test_bad_csv_bytes_with_resealed_digest(mutate):
    raw=(FIXTURES/'pixels.csv').read_bytes();bad=mutate(raw);assert bad!=raw
    value=body();value['csv']['sha256']=hashlib.sha256(bad).hexdigest();seal(value)
    with pytest.raises(ValueError):decode_csv(bad,value)


def test_csv_digest_targets_and_infinity_are_distinct():
    raw=(FIXTURES/'pixels.csv').read_bytes()
    with pytest.raises(ValueError,match='CONTENT_DIGEST'):decode_csv(raw+b'\n',body())
    doc=c.DataModelV3.model_validate(body('nonfinite'));table=decode_csv((FIXTURES/'nonfinite.csv').read_bytes(),doc)
    assert missing_statistics(table.X,table.y,doc.targets).column_missing_counts==[3,0,1,0]
    assert doc.missing.infinity_count==2 and doc.targets.missing_count==1
    bad=body('means');bad['targets']['missing_count']=0;seal(bad)
    with pytest.raises(ValueError,match='TARGET_MISSING_COUNT'):
        decode_csv((FIXTURES/'means.csv').read_bytes(),bad)


def test_pure_contracts_and_csv_under_denied_io(monkeypatch):
    import builtins, socket, sqlite3, time
    raw=(FIXTURES/'components.csv').read_bytes();value=body('components')
    def deny(*args, **kwargs):raise AssertionError('Contract attempted IO or clock access')
    monkeypatch.setattr(builtins,'open',deny);monkeypatch.setattr(Path,'open',deny)
    monkeypatch.setattr(socket,'socket',deny);monkeypatch.setattr(time,'time',deny)
    monkeypatch.setattr(sqlite3,'connect',deny)
    doc=parse_data_document(value)
    decode_csv(raw,doc);c.export_schema();c.require_complete_batches(doc,doc.rows.row_ids)


def test_v2_unchanged_schema_identity_and_read_dispatch():
    from test_contract_v2 import document
    value=document();before=copy.deepcopy(value)
    assert parse_data_document(value).model_dump()==before
    assert parse_data_document(json.dumps(value)).model_dump()==before
    assert json.loads((ROOT/'docs/contracts/schema_v2.schema.json').read_text('utf-8'))==v2.export_schema()
    assert v2.fingerprint({'b':2,'a':1})=='43258cff783fe7036d8a43033f830adfc60ec037382473548ac742b888292777'
    assert value==before
    for field in ['batch_ids','protocol_ref','parents']:
        extra=copy.deepcopy(value);extra[field]=None
        with pytest.raises(ValidationError):parse_data_document(extra)


@pytest.mark.parametrize('path,expected', [
    ('src-python/spectrumagent/contracts/schema_v2.py','f8ef4614025fd399e5aa7637f292c0c52cf839813eefcbdbbfbeec33a4397fde'),
    ('docs/contracts/schema_v2.schema.json','5c8f1d4e370b56be2ba84e2f36e6bfd8c463db4e6a3cb4e704433c0b3eeb3fdb'),
    ('tests/fixtures/operator-identities-c15869d.json','4228447eba451618917521a4302d043621715bc8f1f5401e4e7476585fbac5b0')])
def test_frozen_n00_v2_bytes(path,expected):
    assert hashlib.sha256((ROOT/path).read_bytes().replace(b'\r\n',b'\n')).hexdigest()==expected


def test_mutated_model_instances_are_revalidated():
    doc=c.DataModelV3.model_validate(body('pixels'))
    doc.rows.batch_ids[0]='unknown'
    with pytest.raises(ValueError):c.require_complete_batches(doc,doc.rows.row_ids)
    with pytest.raises(ValueError):decode_csv((FIXTURES/'pixels.csv').read_bytes(),doc)
    doc=c.DataModelV3.model_validate(body('pixels'))
    doc.spatial.rows[0]=-1
    with pytest.raises(ValueError):encode_csv([[1,10],[109,190]],[0,1],matrix=doc.matrix,targets=doc.targets,rows=doc.rows,spatial=doc.spatial)


def test_nan_is_not_a_missing_target_or_an_unknown_class():
    raw=(FIXTURES/'class-missing.csv').read_bytes();doc=c.DataModelV3.model_validate(body('class-missing'))
    table=decode_csv(raw,doc)
    assert table.y==('NaN',None,'unknown') and doc.targets.missing_count==1
    assert doc.missing.infinity_count==0 and doc.missing.column_missing_counts==[0,0]
    for target in [float('nan'),float('inf')]:
        value=c.Targets(kind='regression',dtype='float64',unit=None,classes={},missing_count=0)
        with pytest.raises(ValueError):missing_statistics([[1.0]],[target],value)


@pytest.mark.parametrize('case',[case for case in CASES if case['name'] in ('pixels','centers','stride','means','medians','eroded')],ids=lambda x:x['name'])
def test_support_evidence_and_synthetic_inputs(case):
    doc=c.DataModelV3.model_validate(body(case['name']))
    evidence=json.loads((FIXTURES/(case['name']+'.support.json')).read_text('utf-8'))
    inputs=json.loads((FIXTURES/'synthetic-inputs.json').read_text('utf-8'))
    c.verify_support(doc,evidence)
    for source in doc.sources:
        assert source.source_parts['synthetic_cube']==v2.fingerprint(inputs[source.source_id]['cube'])
        assert source.annotation_sha256==v2.fingerprint(inputs[source.source_id]['annotation'])
    bad=copy.deepcopy(evidence);bad[0]['row_id']='wrong-row'
    with pytest.raises(ValueError,match='SUPPORT_ROW'):c.verify_support(doc,bad)
    bad=copy.deepcopy(evidence);bad[0]['pixels']=[[99,99]]
    with pytest.raises(ValueError,match='SUPPORT_CONTENT'):c.verify_support(doc,bad)


@pytest.mark.parametrize('pixels', [[],[[1,0],[0,0]],[[0,0],[0,0]],[[True,0]],[[0,-1]],[[0,0,1]]])
def test_support_rejects_unsorted_duplicate_or_invalid_coordinates(pixels):
    with pytest.raises(ValueError):c.support_fingerprint('source','region',pixels)


def test_extraction_identity_and_definitions_do_not_register_a_kernel():
    value=body('means');value['extraction']['implementation']={'canonical_id':'spectral.extract.region_mean','adapter':'extraction.image','implementation_version':'test-only'}
    c.DataModelV3.model_validate(seal(value))
    value['extraction']['implementation']['adapter']='arbitrary.handler'
    with pytest.raises(ValueError,match='EXTRACTION_IDENTITY'):c.DataModelV3.model_validate(seal(value))
    value=body('eroded');value['extraction']['params']['radius']=2
    with pytest.raises(ValueError,match='ERODED_SUPPORT_INSUFFICIENT'):c.DataModelV3.model_validate(seal(value))


def test_batch_revision_creates_new_content_and_explicit_parent_without_reextraction():
    original=body('pixels');old_bytes=(FIXTURES/'pixels.csv').read_bytes();old_table=decode_csv(old_bytes,original)
    updated=copy.deepcopy(original)
    updated['identity'].update(artifact_id='pixels-revised',snapshot_id='snapshot-pixels-revised')
    updated['creation']='derived'
    updated['parents']=[dict(kind='data_model_v3',schema_version=3,project_id=original['identity']['project_id'],artifact_id=original['identity']['artifact_id'],snapshot_id=original['identity']['snapshot_id'],data_fingerprint=original['identity']['data_fingerprint'],content_sha256=hashlib.sha256((FIXTURES/'pixels.meta.json').read_bytes()).hexdigest())]
    updated['rows']['batch_ids'][0]='B3';updated['batch_declaration']['revision']=2
    evidence=json.loads((FIXTURES/'pixels.batch.json').read_text('utf-8'));evidence['batch_ids'][0]='B3';evidence['revision']=2
    updated['batch_declaration']['evidence_sha256']=v2.fingerprint(evidence)
    with pytest.raises(ValueError):decode_csv(old_bytes,seal(updated))
    new_bytes=encode_csv(old_table.X,old_table.y,matrix=c.Matrix.model_validate(updated['matrix']),targets=c.Targets.model_validate(updated['targets']),rows=c.RowAlignment.model_validate(updated['rows']),spatial=c.SpatialCoordinates.model_validate(updated['spatial']))
    updated['csv']['sha256']=hashlib.sha256(new_bytes).hexdigest();doc=c.DataModelV3.model_validate(seal(updated))
    assert decode_csv(new_bytes,doc).X==old_table.X
    c.verify_batch_declaration(doc,evidence)
    assert new_bytes!=old_bytes and original==body('pixels') and (FIXTURES/'pixels.csv').read_bytes()==old_bytes


@pytest.mark.parametrize('raw',[b'\xef\xbb\xbf{}','{}'.encode('utf-16'),b'\xff'])
def test_json_bytes_do_not_autodetect_other_encodings(raw):
    with pytest.raises((ValueError,UnicodeError)):parse_data_document(raw)


@pytest.mark.parametrize('name,path',[
    ('pixels',['identity','snapshot_id']),('pixels',['csv','sha256']),('pixels',['rows','batch_ids']),
    ('pixels',['batch_declaration','revision']),('pixels',['batch_declaration','evidence_sha256']),
    ('pixels',['extraction','definition_version']),('pixels',['extraction','implementation']),
    ('pixels',['sources',0,'source_parts']),('pixels',['support',0,'support_sha256']),
    ('eroded',['extraction','params','quality_filter']),('eroded',['extraction','params','minimum_retained_pixels']),
    ('components',['protocol_ref','sha256']),('components',['parents',0,'content_sha256'])])
def test_nested_required_fields(name,path):
    value=body(name);obj=value
    for key in path[:-1]:obj=obj[key]
    del obj[path[-1]]
    with pytest.raises(ValueError):c.DataModelV3.model_validate(seal(value))


def test_unknown_class_and_missing_batch_text_do_not_get_coerced():
    original=(FIXTURES/'pixels.csv').read_bytes()
    for bad in [original.replace(b',0,0,0,1,10',b',0,0,2,1,10'),
                original.replace(b',B1,source:',b',unknown,source:'),
                original.replace(b'f000001',b'row_id'),original.replace(b'1,10',b',10')]:
        assert bad!=original
        value=body();value['csv']['sha256']=hashlib.sha256(bad).hexdigest();seal(value)
        with pytest.raises(ValueError):decode_csv(bad,value)
    value=body('uint64');value['missing']['infinity_count']=1
    with pytest.raises(ValueError,match='INTEGER_NONFINITE'):c.DataModelV3.model_validate(seal(value))
    doc=c.DataModelV3.model_validate(body('pixels'))
    evidence=json.loads((FIXTURES/'pixels.batch.json').read_text('utf-8'))
    with pytest.raises(ValueError):c.verify_batch_declaration(doc,{**evidence,'handler':'run'})


def test_integer_pixel_support_matches_canonical_contract():
    pixels = [[0, 0], [1, 42], [2, 9007199254740991]]
    for source, region in [('source', 'region'), ('咖啡"豆', 'α\\β'), ('é', '豆🌱')]:
        expected = v2.fingerprint(dict(profile='SA-SUPPORT-1', source_id=source,
                                       region_id=region, coordinate_base=0, pixels=pixels))
        assert c.support_fingerprint(source, region, pixels) == expected
    for invalid in ['e\u0301', b'valid', ' unknown', 'bad\nname']:
        with pytest.raises(ValueError):
            c.support_fingerprint(invalid, 'region', pixels)
