"""Contract assertions only: no production reader, runner, rasterizer or API."""
import copy
import hashlib
import json
from pathlib import Path
import subprocess
import sys

import pytest
from pydantic import ValidationError

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'src-python'))

from spectrumagent.contracts import schema_v2 as c


def axis(**patch):
    body = dict(axis_kind='wavelength', feature_count=2, wavelengths=[1000, 1010],
                wavelength_unit='nm', names=None, units=None,
                fingerprint_policy='definition_only', implementation=None, axis_sha256=None)
    body.update(patch)
    value = c.Axis.model_validate(body)
    if value.axis_kind != 'unknown':
        body['axis_sha256'] = c.axis_fingerprint(value)
    return c.Axis.model_validate(body)


def semantics(**patch):
    return dict(stage='reflectance', quantity='reflectance', unit='1', scale=1, offset=0,
                declaration_source='user', warnings=[], **patch)


def step(**patch):
    value = dict(operation={'canonical_id': 'spectral.snv', 'adapter': 'experiments.pipeline',
                            'implementation_version': '1'}, params={'ddof': 1}, fit_state='not_required',
                 fitted_state_sha256=None, fitted_state_ref=None)
    value.update(patch)
    return value


def processing(**patch):
    body = dict(path='none', input_values=semantics(), b01=None, steps=[], state='known',
                transform_fingerprint=None)
    body.update(patch)
    value = c.Processing.model_validate(body)
    if value.state == 'known':
        body['transform_fingerprint'] = c.transform_fingerprint(value)
    return c.Processing.model_validate(body)


def document():
    return dict(kind='data_model_v2', schema_version=2,
                identity=dict(project_id='project-A', artifact_id='table-A', snapshot_id='snapshot-A',
                              data_fingerprint='a'*64, origin='native_v2'),
                shape_kind='spectral_table',
                matrix=dict(array_name='X', shape=[2, 2], source_dtype='uint16', storage_dtype='uint16',
                            value_origin='source', precision='preserve'),
                targets=dict(kind='classification', array_name='y', dtype='integer', unit=None,
                             classes={'0': 'PE', '1': 'PET'}, missing_count=0),
                rows=dict(row_ids=['r1', 'r2'], source_ids=['source-A', 'source-A'],
                          region_ids=['r-0001', -1], sample_ids=[None, None],
                          group_ids=['source:source-A', 'source:source-A'], grouping_scope_id='split-A',
                          grouping_basis='source', sample_mapping_status='unknown'),
                spatial=dict(coordinate_base=0, rows=[0, 1], cols=[0, 1], source_shapes={'source-A': [2, 2]}),
                axis=axis().model_dump(), values=semantics(), processing=processing().model_dump(),
                fitting=dict(scope='none', split_id=None, fold_id=None, training_fingerprint=None, state_refs=[]),
                missing=dict(row_missing_storage='embedded', row_missing_counts=[0, 1],
                             rows_with_missing=None, max_row_missing=None, row_missing_ref=None, row_missing_sha256=None,
                             column_missing_counts=[0, 1], all_missing_columns=[],
                             infinity_count=0, policy='preserve', target_policy='no_implicit_fill_or_drop'),
                export=dict(export_id='export-A', container='csv', scope='table', data_file='exports/data.csv',
                            metadata_file='exports/data.meta.json', file_sha256='b'*64,
                            created_at='2026-12-07T10:00:00Z'))


def cube_document(storage='summary_only'):
    body = document()
    body.update(shape_kind='cube', rows=None, spatial=None)
    body['matrix'].update(array_name='cube', shape=[1, 2, 2])
    body['export'].update(container='envi', scope='full_cube', data_file='exports/cube.img')
    body['missing'].update(row_missing_storage=storage, row_missing_counts=None, rows_with_missing=1, max_row_missing=1)
    if storage == 'sidecar':
        body['missing'].update(row_missing_ref='exports/row_missing.npz', row_missing_sha256='c'*64)
    return body


def action(kind='operator_execute_once'):
    body = dict(kind=kind, card_id='card-A', idempotency_key='op-00000001', plan_id='plan-A', plan_revision=2,
                inputs=[dict(resource_id='table-A', snapshot_id='snapshot-A', data_fingerprint='a'*64)])
    variant = dict(variant_id='variant-A', baseline=False, recipe_version_id=None, steps=[step()])
    if kind == 'operator_add_to_plan':
        return c.AddToPlan.model_validate({**body, 'steps': [step()], 'insert_at': 0})
    if kind == 'operator_compare_plans':
        other = copy.deepcopy(variant)
        other['variant_id'] = 'variant-B'
        other['steps'][0]['params']['ddof'] = 0
        return c.ComparePlans.model_validate({**body, 'variants': [variant, other], 'split_id': None, 'seed': 42})
    return c.ExecuteOnce.model_validate({**body, 'variant': variant})


def submission(value=None):
    value = value or action()
    digest = value.intent_sha256()
    return dict(kind='operator_submission_check', action=value.model_dump(),
                card=dict(kind='operator_action_card', project_id='project-A', session_id='chat-A',
                          card_id='card-A', idempotency_key='op-00000001', intent_sha256=digest,
                          issued_at_ms=1000, expires_at_ms=2000),
                server_project_id='project-A', server_session_id='chat-A', current_intent_sha256=digest,
                now_ms=1500, prior=None)


def test_json_schema_exports_match_committed_artifact_readonly(monkeypatch):
    def deny_write(*args, **kwargs):
        pytest.fail('Schema tests must not write artifacts; use the explicit command in data-model-v2.md')
    monkeypatch.setattr(Path, 'write_text', deny_write)
    monkeypatch.setattr(Path, 'write_bytes', deny_write)
    schema = c.export_schema()
    assert schema['$schema'].endswith('2020-12/schema')
    assert schema['discriminator']['propertyName'] == 'kind'
    assert len(schema['oneOf']) == 9
    assert all(definition.get('additionalProperties') is False for definition in schema['$defs'].values()
               if definition.get('type') == 'object')
    path = ROOT / 'docs/contracts/schema_v2.schema.json'
    assert json.loads(path.read_text('utf-8')) == schema, (
        'Schema artifact differs; regenerate explicitly with the command in docs/contracts/data-model-v2.md')


def test_native_document_and_json_are_equivalent():
    body = document()
    parsed = c.DataModelV2.model_validate(body)
    assert parsed.model_dump() == body
    assert c.DataModelV2.model_validate_json(json.dumps(body)).model_dump() == body


@pytest.mark.parametrize('name', list(c.DataModelV2.model_fields))
def test_root_required_fields_cannot_be_omitted(name):
    body = document()
    del body[name]
    with pytest.raises(ValidationError):
        c.DataModelV2.model_validate(body)


@pytest.mark.parametrize(('section', 'name'), [
    ('identity', 'data_fingerprint'), ('matrix', 'source_dtype'), ('targets', 'dtype'),
    ('rows', 'sample_ids'), ('spatial', 'coordinate_base'), ('axis', 'fingerprint_policy'),
    ('values', 'scale'), ('processing', 'b01'), ('fitting', 'scope'),
    ('missing', 'infinity_count'), ('export', 'metadata_file'),
    ('missing', 'row_missing_storage'), ('missing', 'rows_with_missing'), ('missing', 'max_row_missing'),
    ('missing', 'row_missing_ref'), ('missing', 'row_missing_sha256'),
])
def test_nested_required_includes_explicit_unknown(section, name):
    body = document()
    del body[section][name]
    with pytest.raises(ValidationError):
        c.DataModelV2.model_validate(body)


@pytest.mark.parametrize(('section', 'name', 'value'), [
    ('values', 'stage', 'radiance'), ('matrix', 'source_dtype', 'float128'),
    ('axis', 'axis_kind', 'pca'), ('targets', 'kind', 'auto'), ('export', 'container', 'hdf5'),
    ('fitting', 'scope', 'full_data'), ('missing', 'policy', 'fill_zero'),
    ('matrix', 'shape', ['2', 2]), ('spatial', 'coordinate_base', '0'),
    ('missing', 'row_missing_storage', 'auto'),
])
def test_closed_enums_and_strict_types(section, name, value):
    body = document()
    body[section][name] = value
    with pytest.raises(ValidationError):
        c.DataModelV2.model_validate(body)


def test_matrix_precision_and_csv_cube_constraints():
    for patch in ({'storage_dtype': 'float32'}, {'precision': 'float64', 'storage_dtype': 'float64'}):
        body = document()
        body['matrix'].update(patch)
        with pytest.raises(ValidationError):
            c.DataModelV2.model_validate(body)
    body = document()
    body['matrix'].update(value_origin='computed', precision='float64', storage_dtype='float64')
    assert c.DataModelV2.model_validate(body).matrix.storage_dtype == 'float64'
    body['matrix'].update(precision='float32_lossy', storage_dtype='float32')
    c.DataModelV2.model_validate(body)
    body.update(shape_kind='cube', rows=None, spatial=None)
    body['matrix'].update(array_name='cube', shape=[1, 2, 2])
    body['missing'].update(row_missing_storage='summary_only', row_missing_counts=None, rows_with_missing=1, max_row_missing=1)
    body['export']['scope'] = 'full_cube'
    with pytest.raises(ValidationError, match='CSV_CUBE_UNAVAILABLE'):
        c.DataModelV2.model_validate(body)
    body['export'].update(container='envi', data_file='exports/data.img', metadata_file=None)
    c.DataModelV2.model_validate(body)
    body = document()
    body['export']['metadata_file'] = None
    with pytest.raises(ValidationError, match='CSV_METADATA_REQUIRED'):
        c.DataModelV2.model_validate(body)


@pytest.mark.parametrize('shape_kind', ['spectral_table', 'feature_table', 'cube'])
@pytest.mark.parametrize('axis_kind', ['wavelength', 'component', 'feature', 'unknown'])
def test_shape_and_axis_kind_cross_validation(shape_kind, axis_kind):
    body = document()
    body['shape_kind'] = shape_kind
    if axis_kind in ('component', 'feature'):
        body['axis'] = axis(axis_kind=axis_kind, wavelengths=None, wavelength_unit=None,
                            names=['PC1', 'PC2'] if axis_kind == 'component' else ['area', 'slope'],
                            units=['1', '1']).model_dump()
    elif axis_kind == 'unknown':
        body['axis'] = axis(axis_kind='unknown', wavelengths=None, wavelength_unit=None).model_dump()
    if shape_kind == 'cube':
        body.update(rows=None, spatial=None)
        body['matrix'].update(array_name='cube', shape=[1, 2, 2])
        body['export'].update(container='npz', scope='full_cube', data_file='exports/cube.npz')
        body['missing'].update(row_missing_storage='summary_only', row_missing_counts=None, rows_with_missing=1, max_row_missing=1)
    allowed = (shape_kind == 'cube' or axis_kind == 'unknown' or
               (shape_kind == 'spectral_table' and axis_kind == 'wavelength') or
               (shape_kind == 'feature_table' and axis_kind in ('component', 'feature')))
    if allowed:
        assert c.DataModelV2.model_validate(body).axis.axis_kind == axis_kind
        assert c.DataModelV2.model_validate_json(json.dumps(body)).shape_kind == shape_kind
    else:
        with pytest.raises(ValidationError, match='SHAPE_AXIS_KIND_MISMATCH'):
            c.DataModelV2.model_validate(body)
        with pytest.raises(ValidationError, match='SHAPE_AXIS_KIND_MISMATCH'):
            c.DataModelV2.model_validate_json(json.dumps(body))


def test_five_ids_preserve_scope_and_never_infer_physical_samples():
    body = document()
    body['rows']['source_ids'] = ['source-A', 'source-B']
    body['rows']['row_ids'] = ['same-row', 'same-row']
    body['rows']['region_ids'] = ['r-0001', 'r-0001']
    body['rows']['group_ids'] = ['source:source-A', 'source:source-B']
    body['spatial'] = None
    assert c.DataModelV2.model_validate(body).rows.sample_ids == [None, None]
    body['rows']['group_ids'] = ['region:r-0001', 'region:r-0001']
    with pytest.raises(ValidationError, match='GROUP_DERIVATION_INVALID'):
        c.DataModelV2.model_validate(body)
    body['rows'].update(grouping_basis='sample', sample_ids=['object-A', 'object-A'],
                        group_ids=['sample:object-A', 'sample:object-A'])
    with pytest.raises(ValidationError, match='SAMPLE_MAPPING_NOT_CONFIRMED'):
        c.DataModelV2.model_validate(body)
    body['rows']['sample_mapping_status'] = 'user_confirmed'
    c.DataModelV2.model_validate(body)
    body['rows']['sample_ids'][1] = None
    with pytest.raises(ValidationError, match='GROUP_DERIVATION_INVALID'):
        c.DataModelV2.model_validate(body)


def test_missing_statistics_are_preserved_and_declarations_not_rewritten():
    body = document()
    body['missing'].update(row_missing_counts=[1, 2], column_missing_counts=[1, 2], all_missing_columns=[1], infinity_count=1)
    body['values']['warnings'] = ['range suggests another stage; declaration retained']
    original = copy.deepcopy(body)
    result = c.DataModelV2.model_validate(body)
    assert result.values.stage == 'reflectance'
    assert result.missing.infinity_count == 1
    assert body == original
    body['missing']['all_missing_columns'] = []
    with pytest.raises(ValidationError, match='ALL_MISSING_COLUMNS_INVALID'):
        c.DataModelV2.model_validate(body)
    body['missing']['all_missing_columns'] = [1]
    body['missing']['row_missing_counts'] = [0, 0]
    with pytest.raises(ValidationError, match='MISSING_COUNTS_DISAGREE'):
        c.DataModelV2.model_validate(body)


def test_cube_summary_only_uses_required_bounded_summaries_without_pixel_counts():
    body = cube_document()
    parsed = c.DataModelV2.model_validate(body)
    assert parsed.missing.row_missing_storage == 'summary_only'
    assert parsed.missing.row_missing_counts is None
    assert parsed.missing.rows_with_missing == parsed.missing.max_row_missing == 1
    assert parsed.missing.row_missing_ref is None and parsed.missing.row_missing_sha256 is None
    assert c.DataModelV2.model_validate_json(json.dumps(body)).model_dump() == body
    body['matrix']['shape'] = [1000, 1000, 2]
    # Declaring a million pixels neither embeds nor generates a million counters.
    assert c.DataModelV2.model_validate(body).missing.row_missing_counts is None
    for field, value, error in [
        ('rows_with_missing', 1000001, 'MISSING_ROW_SUMMARY_OUT_OF_BOUNDS'),
        ('max_row_missing', 3, 'MISSING_ROW_SUMMARY_OUT_OF_BOUNDS'),
        ('rows_with_missing', None, 'MISSING_ROW_SUMMARY_REQUIRED'),
        ('max_row_missing', None, 'MISSING_ROW_SUMMARY_REQUIRED'),
        ('row_missing_counts', [0, 1], 'MISSING_ROW_COUNTS_MUST_BE_EXTERNAL'),
        ('row_missing_ref', 'exports/row_missing.npz', 'MISSING_ROW_SIDECAR_FORBIDDEN'),
        ('row_missing_sha256', 'c'*64, 'MISSING_ROW_SIDECAR_FORBIDDEN'),
    ]:
        invalid = copy.deepcopy(body)
        invalid['missing'][field] = value
        with pytest.raises(ValidationError, match=error):
            c.DataModelV2.model_validate(invalid)
    body = cube_document()
    body['missing'].update(rows_with_missing=0, max_row_missing=0, column_missing_counts=[0, 0])
    assert c.DataModelV2.model_validate(body).missing.rows_with_missing == 0


def test_cube_sidecar_requires_a_reference_and_sha_without_reading_files():
    body = cube_document('sidecar')
    body['missing']['row_missing_ref'] = 'exports/not-created/row_missing.npz'
    assert c.DataModelV2.model_validate(body).model_dump() == body
    for field in ('row_missing_ref', 'row_missing_sha256'):
        invalid = copy.deepcopy(body)
        invalid['missing'][field] = None
        with pytest.raises(ValidationError, match='MISSING_ROW_SIDECAR_REQUIRED'):
            c.DataModelV2.model_validate(invalid)
    for field, value in [('row_missing_ref', '../outside.npz'), ('row_missing_sha256', 'not-a-sha256')]:
        invalid = copy.deepcopy(body)
        invalid['missing'][field] = value
        with pytest.raises(ValidationError):
            c.DataModelV2.model_validate(invalid)


def test_cube_embedded_missing_counts_are_rejected():
    body = cube_document()
    body['missing'].update(row_missing_storage='embedded', row_missing_counts=[0, 1])
    with pytest.raises(ValidationError, match='CUBE_MISSING_STORAGE_INVALID'):
        c.DataModelV2.model_validate(body)
    body['missing'].update(row_missing_storage=None, row_missing_counts=None)
    with pytest.raises(ValidationError, match='CUBE_MISSING_STORAGE_INVALID'):
        c.DataModelV2.model_validate(body)


def test_table_embedded_counts_and_optional_summaries_must_agree():
    body = document()
    assert c.DataModelV2.model_validate(body).missing.rows_with_missing is None
    body['missing'].update(rows_with_missing=1, max_row_missing=1)
    assert c.DataModelV2.model_validate(body).model_dump() == body
    for field, value, error in [
        ('row_missing_counts', [1], 'MISSING_ROW_COUNTS_INVALID'),
        ('row_missing_counts', [], 'MISSING_ROW_COUNTS_REQUIRED'),
        ('row_missing_counts', None, 'MISSING_ROW_COUNTS_REQUIRED'),
        ('rows_with_missing', 2, 'MISSING_ROW_SUMMARY_MISMATCH'),
        ('max_row_missing', 2, 'MISSING_ROW_SUMMARY_MISMATCH'),
        ('row_missing_ref', 'exports/row_missing.npz', 'MISSING_ROW_SIDECAR_FORBIDDEN'),
        ('row_missing_sha256', 'c'*64, 'MISSING_ROW_SIDECAR_FORBIDDEN'),
    ]:
        invalid = copy.deepcopy(body)
        invalid['missing'][field] = value
        with pytest.raises(ValidationError, match=error):
            c.DataModelV2.model_validate(invalid)


@pytest.mark.parametrize('storage', ['sidecar', 'summary_only', None])
def test_native_tables_require_embedded_missing_counts(storage):
    body = document()
    body['missing'].update(row_missing_storage=storage, row_missing_counts=None, rows_with_missing=1, max_row_missing=1)
    if storage == 'sidecar':
        body['missing'].update(row_missing_ref='exports/row_missing.npz', row_missing_sha256='c'*64)
    with pytest.raises(ValidationError, match='TABLE_MISSING_STORAGE_INVALID'):
        c.DataModelV2.model_validate(body)


@pytest.mark.parametrize('shape_kind', ['spectral_table', 'cube'])
def test_legacy_missing_statistics_remain_unknown_and_are_never_synthesized(shape_kind):
    body = cube_document() if shape_kind == 'cube' else document()
    body['identity']['origin'] = 'legacy_readonly'
    body['missing'].update(row_missing_storage=None, row_missing_counts=None, rows_with_missing=None,
                           max_row_missing=None, column_missing_counts=None, all_missing_columns=None, infinity_count=None)
    original = copy.deepcopy(body)
    assert c.DataModelV2.model_validate(body).model_dump() == original
    assert body == original
    body['missing'].update(row_missing_storage='embedded', row_missing_counts=[0, 1])
    with pytest.raises(ValidationError, match='LEGACY_MISSING_STORAGE_MUST_BE_UNKNOWN'):
        c.DataModelV2.model_validate(body)


@pytest.mark.parametrize('shape_kind', ['spectral_table', 'cube'])
@pytest.mark.parametrize('field', ['column_missing_counts', 'all_missing_columns', 'infinity_count'])
def test_native_table_and_cube_require_column_and_infinity_statistics(shape_kind, field):
    body = cube_document() if shape_kind == 'cube' else document()
    body['missing'][field] = None
    with pytest.raises(ValidationError, match='NATIVE_MISSING_STATISTICS_REQUIRED|ALL_MISSING_COLUMNS_INVALID'):
        c.DataModelV2.model_validate(body)


def test_legacy_readonly_unknowns_are_not_synthesized():
    body = document()
    body['identity'].update(origin='legacy_readonly', snapshot_id=None, data_fingerprint=None)
    body['matrix'].update(source_dtype='unknown', storage_dtype='unknown', value_origin='unknown', precision='unknown')
    body['rows'].update(row_ids=[None, None], source_ids=[None, None], region_ids=[-1, -1], group_ids=[None, None],
                        grouping_scope_id=None, grouping_basis='unknown')
    body['spatial'] = None
    body['axis'] = axis(axis_kind='unknown', wavelengths=None, wavelength_unit=None).model_dump()
    body['processing'] = processing(path='unknown', state='unknown').model_dump()
    body['values'].update(stage='unknown', quantity='unknown', scale=None, offset=None, declaration_source='legacy_unknown')
    body['missing']['row_missing_storage'] = None
    parsed = c.DataModelV2.model_validate(body)
    assert parsed.model_dump() == body
    assert parsed.rows.sample_ids == [None, None]


def test_canonical_vectors_key_order_numbers_and_unicode():
    first = {'b': 2, 'a': 1}
    assert c.canonical_json(first) == '{"a":1,"b":2}'
    assert c.fingerprint(first) == '43258cff783fe7036d8a43033f830adfc60ec037382473548ac742b888292777'
    assert c.fingerprint(first) == c.fingerprint({'a': 1.0, 'b': 2.0})
    assert c.canonical_json([-0.0, 1e-7, 1e12]) == '[0,0.0000001,1000000000000]'
    assert c.fingerprint({'label': 'e\u0301'}) == c.fingerprint({'label': 'é'})
    for bad in (float('nan'), float('inf'), 9007199254740992, 1e20, {'é': 1, 'e\u0301': 2}):
        with pytest.raises(ValueError):
            c.fingerprint(bad)


def test_axis_units_order_and_explicit_implementation_policy():
    a = axis()
    b = axis(wavelengths=[1, 1.01], wavelength_unit='μm')
    assert a.axis_sha256 == b.axis_sha256
    with pytest.raises(ValidationError, match='AXIS_ORDER_INVALID'):
        axis(wavelengths=[1010, 1000])
    with pytest.raises(ValidationError, match='AXIS_IMPLEMENTATION_REQUIRED'):
        axis(fingerprint_policy='implementation_bound')
    implementation = {'canonical_id': 'pca', 'adapter': 'experiments.pipeline', 'implementation_version': '1'}
    bound = axis(fingerprint_policy='implementation_bound', implementation=implementation)
    implementation['implementation_version'] = '2'
    upgraded = axis(fingerprint_policy='implementation_bound', implementation=implementation)
    assert bound.axis_sha256 != upgraded.axis_sha256
    assert bound.axis_sha256 != a.axis_sha256
    with pytest.raises(ValidationError, match='AXIS_WAVELENGTH_FORBIDDEN'):
        axis(axis_kind='component', names=['PC1', 'PC2'], units=['1', '1'])


def test_pca_compatibility_requires_same_frozen_state_not_same_source():
    components = axis(axis_kind='component', wavelengths=None, wavelength_unit=None, names=['PC1', 'PC2'], units=['1', '1'])
    one = step(operation={'canonical_id': 'pca', 'adapter': 'experiments.pipeline', 'implementation_version': '1'},
               params={'n_components': 2}, fit_state='frozen', fitted_state_sha256='1'*64, fitted_state_ref='fits/one.json')
    two = copy.deepcopy(one)
    two['fitted_state_sha256'] = '2'*64
    first, second = processing(path='table_run', steps=[one]), processing(path='table_run', steps=[two])
    check = dict(kind='prediction_compatibility', expected_axis=components.model_dump(), actual_axis=components.model_dump(),
                 expected_transform_fingerprint=first.transform_fingerprint, actual_transform_fingerprint=second.transform_fingerprint)
    with pytest.raises(ValidationError, match='PREDICTION_TRANSFORM_MISMATCH'):
        c.PredictionCompatibility.model_validate(check)
    two['fitted_state_sha256'] = '1'*64
    two['fitted_state_ref'] = 'moved/one.json'
    check['actual_transform_fingerprint'] = processing(path='table_run', steps=[two]).transform_fingerprint
    assert c.PredictionCompatibility.model_validate(check)
    assert not {'source_id', 'source_table_id', 'data_fingerprint'} & c.PredictionCompatibility.model_fields.keys()
    check['actual_transform_fingerprint'] = None
    with pytest.raises(ValidationError, match='PREDICTION_TRANSFORM_UNKNOWN'):
        c.PredictionCompatibility.model_validate(check)
    unknown = axis(axis_kind='unknown', wavelengths=None, wavelength_unit=None)
    check.update(expected_axis=unknown.model_dump(), actual_axis=unknown.model_dump())
    with pytest.raises(ValidationError, match='PREDICTION_AXIS_UNKNOWN'):
        c.PredictionCompatibility.model_validate(check)


def test_b01_is_required_only_for_known_image_runs():
    with pytest.raises(ValidationError, match='B01_REQUIRED'):
        processing(path='image_run')
    fixed = {**step(), 'branch': 'passthrough'}
    image = processing(path='image_run', b01=fixed)
    assert image.b01.branch == 'passthrough'
    with pytest.raises(ValidationError, match='B01_FORBIDDEN'):
        processing(path='table_run', b01=fixed)
    with pytest.raises(ValidationError, match='TRANSFORM_STATE_INCOMPLETE'):
        processing(path='table_run', steps=[step(fit_state='unfitted')])


@pytest.mark.parametrize('branch', ['reference', 'scale', 'passthrough'])
def test_b01_never_has_fitted_state(branch):
    fixed = {**step(), 'branch': branch}
    assert c.B01.model_validate(fixed).fit_state == 'not_required'
    for state in ('unfitted', 'frozen', 'unknown'):
        invalid = {**fixed, 'fit_state': state}
        if state == 'frozen':
            invalid.update(fitted_state_sha256='a'*64, fitted_state_ref='fits/b01.json')
        with pytest.raises(ValidationError):
            c.B01.model_validate(invalid)
    for field, value in [('fitted_state_sha256', 'a'*64), ('fitted_state_ref', 'fits/b01.json')]:
        with pytest.raises(ValidationError):
            c.B01.model_validate({**fixed, field: value})
    image = processing(path='image_run', b01=fixed).model_dump()
    image['b01'].update(fit_state='frozen', fitted_state_sha256='a'*64)
    with pytest.raises(ValidationError):
        c.Processing.model_validate(image)


@pytest.mark.parametrize(('field', 'value'), [
    ('split_id', 'split-A'), ('fold_id', 0), ('training_fingerprint', 'a'*64),
    ('state_refs', ['fits/pca.json']),
])
def test_unknown_fit_scope_forbids_fit_evidence(field, value):
    body = dict(scope='unknown', split_id=None, fold_id=None, training_fingerprint=None, state_refs=[])
    assert c.FitInformation.model_validate(body).model_dump() == body
    with pytest.raises(ValidationError, match='FIT_UNKNOWN_INVALID'):
        c.FitInformation.model_validate({**body, field: value})


def test_fitting_bounds_and_parameter_versions_are_identity():
    with pytest.raises(ValidationError, match='FIT_FOLD_REQUIRED'):
        c.FitInformation.model_validate(dict(scope='train_fold', split_id='split-A', fold_id=None,
                                            training_fingerprint='a'*64, state_refs=[]))
    first = processing(path='table_run', steps=[step()])
    different = step()
    different['operation']['implementation_version'] = '2'
    assert first.transform_fingerprint != processing(path='table_run', steps=[different]).transform_fingerprint
    different = step(params={'ddof': 0})
    assert first.transform_fingerprint != processing(path='table_run', steps=[different]).transform_fingerprint


def test_region_map_output_is_a_reference_and_scoped_index_only():
    body = dict(kind='region_map', array_ref='exports/region_map.npy',
                region_index=[dict(source_id='A', region_id='r-0001'), dict(source_id='B', region_id='r-0001')])
    parsed = c.RegionMap.model_validate(body)
    assert parsed.model_dump() == body
    assert c.RegionMap.model_validate_json(json.dumps(body)).model_dump() == body
    assert c.RegionMap.model_validate({**body, 'region_index': []}).region_index == []
    with pytest.raises(ValidationError, match='REGION_INDEX_DUPLICATE'):
        c.RegionMap.model_validate({**body, 'region_index': [body['region_index'][0]] * 2})
    for ref in ('../region.npy', '/region.npy', 'E:/region.npy'):
        with pytest.raises(ValidationError):
            c.RegionMap.model_validate({**body, 'array_ref': ref})
    with pytest.raises(ValidationError):
        c.RegionMap.model_validate({**body, 'label_map': 'exports/label_map.npy'})
    for name in ('kind', 'array_ref', 'region_index'):
        invalid = copy.deepcopy(body)
        del invalid[name]
        with pytest.raises(ValidationError):
            c.RegionMap.model_validate(invalid)
    for name in ('source_id', 'region_id'):
        invalid = copy.deepcopy(body)
        del invalid['region_index'][0][name]
        with pytest.raises(ValidationError):
            c.RegionMap.model_validate(invalid)


def test_region_order_reference_vector_does_not_import_raster_or_infer_samples():
    # Already-resolved coverage: this is an independent contract oracle, not a rasterizer.
    policy = c.RegionMapPolicy.model_validate(dict(kind='region_map_policy', order='document_regions', add='last_add_wins',
        erase='clear', uncertain='clear', key='source_id+region_id', unknown_value=-1,
        changes_label_map=False, changes_raster_rule_version=False))
    events = [('add', 'r-0001', [0, 1]), ('add', 'r-0002', [1, 2]),
              ('erase', 'r-0003', [1]), ('uncertain', 'r-0004', [2]), ('add', 'r-0005', [1])]
    def reference(source, entries):
        owners, keys = [policy.unknown_value]*3, []
        for op, region, columns in entries:
            key = (source, region)
            if op == 'add':
                keys.append(key)
            for col in columns:
                owners[col] = keys.index(key) if op == 'add' else policy.unknown_value
        return owners, keys
    assert reference('A', events) == ([0, 2, -1], [('A', 'r-0001'), ('A', 'r-0002'), ('A', 'r-0005')])
    swapped = [events[0], events[1], events[4], events[3], events[2]]
    assert reference('A', swapped)[0] == [0, -1, -1]
    assert reference('A', events)[1][0] != reference('B', events)[1][0]


def test_compare_original_vs_snv_binds_the_same_input_without_a_fake_step():
    body = action('operator_compare_plans').model_dump()
    body['variants'][0] = dict(variant_id='original', baseline=True, recipe_version_id=None, steps=[])
    body['variants'][1] = dict(variant_id='snv', baseline=False, recipe_version_id=None, steps=[step()])
    parsed = c.ComparePlans.model_validate(body)
    assert parsed.variants[0].steps == [] and parsed.variants[0].recipe_version_id is None
    assert parsed.variants[1].steps[0].operation.canonical_id == 'spectral.snv'
    assert parsed.inputs == action().inputs
    assert c.SubmissionCheck.model_validate(submission(parsed)).disposition == 'new'
    reordered = copy.deepcopy(body)
    reordered['variants'].reverse()
    assert c.ComparePlans.model_validate(reordered).intent_sha256() != parsed.intent_sha256()


def test_execute_once_accepts_a_baseline_and_binds_it_to_the_card():
    body = action().model_dump()
    body['variant'] = dict(variant_id='original', baseline=True, recipe_version_id=None, steps=[])
    parsed = c.ExecuteOnce.model_validate(body)
    assert parsed.variant.baseline is True
    assert c.ExecuteOnce.model_validate_json(json.dumps(body)).variant.steps == []
    request = submission(parsed)
    assert c.SubmissionCheck.model_validate(request).disposition == 'new'
    request['action']['variant'].update(baseline=False, steps=[step()])
    with pytest.raises(ValidationError, match='ACTION_STALE'):
        c.SubmissionCheck.model_validate(request)
    addition = action('operator_add_to_plan').model_dump()
    addition['steps'] = []
    with pytest.raises(ValidationError):
        c.AddToPlan.model_validate(addition)


@pytest.mark.parametrize(('baseline', 'recipe', 'steps', 'error'), [
    (True, None, [step()], 'BASELINE_REQUIRES_EMPTY_STEPS_AND_NO_RECIPE'),
    (True, 'recipe-A', [], 'BASELINE_REQUIRES_EMPTY_STEPS_AND_NO_RECIPE'),
    (False, None, [], 'NON_BASELINE_STEPS_REQUIRED'),
    (False, 'recipe-A', [], 'NON_BASELINE_STEPS_REQUIRED'),
])
def test_variant_baseline_flag_and_processing_definition_must_agree(baseline, recipe, steps, error):
    variant = dict(variant_id='A', baseline=baseline, recipe_version_id=recipe, steps=steps)
    with pytest.raises(ValidationError, match=error):
        c.PlanVariant.model_validate(variant)
    body = action().model_dump()
    body['variant'] = variant
    with pytest.raises(ValidationError, match=error):
        c.ExecuteOnce.model_validate(body)


@pytest.mark.parametrize('value', [None, 0, 1, 'true', 'false'])
def test_variant_baseline_is_a_required_strict_boolean(value):
    body = dict(variant_id='A', baseline=value, recipe_version_id=None, steps=[])
    with pytest.raises(ValidationError):
        c.PlanVariant.model_validate(body)
    del body['baseline']
    with pytest.raises(ValidationError):
        c.PlanVariant.model_validate(body)


@pytest.mark.parametrize('kind', ['operator_add_to_plan', 'operator_execute_once', 'operator_compare_plans'])
def test_three_actions_bind_parameters_revisions_and_idempotency(kind):
    request = submission(action(kind))
    assert c.SubmissionCheck.model_validate(request).disposition == 'new'
    digest = request['card']['intent_sha256']
    request['prior'] = dict(idempotency_key='op-00000001', intent_sha256=digest, receipt_id='receipt-A', task_id='task-A')
    assert c.SubmissionCheck.model_validate(request).disposition == 'replay'
    request['prior']['intent_sha256'] = '0'*64
    with pytest.raises(ValidationError, match='ACTION_IDEMPOTENCY_CONFLICT'):
        c.SubmissionCheck.model_validate(request)


@pytest.mark.parametrize(('field', 'value', 'error'), [
    ('now_ms', 2000, 'ACTION_EXPIRED'), ('now_ms', 999, 'ACTION_EXPIRED'),
    ('server_session_id', 'chat-B', 'ACTION_SCOPE_MISMATCH'),
    ('current_intent_sha256', '0'*64, 'ACTION_STALE'),
])
def test_expired_and_foreign_cards_are_rejected(field, value, error):
    body = submission()
    body[field] = value
    with pytest.raises(ValidationError, match=error):
        c.SubmissionCheck.model_validate(body)


def test_changed_snapshot_parameters_or_revision_are_stale():
    for change in ('snapshot', 'parameters', 'revision'):
        body = submission()
        if change == 'snapshot':
            body['action']['inputs'][0]['data_fingerprint'] = 'f'*64
        elif change == 'parameters':
            body['action']['variant']['steps'][0]['params']['ddof'] = 0
        else:
            body['action']['plan_revision'] = 3
        with pytest.raises(ValidationError, match='ACTION_STALE'):
            c.SubmissionCheck.model_validate(body)
    for field in ('tool', 'tool_name', 'handler'):
        body = action().model_dump()
        body[field] = 'arbitrary.call'
        with pytest.raises(ValidationError):
            c.ExecuteOnce.model_validate(body)
    body = action().model_dump()
    body['plan_revision'] = True
    with pytest.raises(ValidationError):
        c.ExecuteOnce.model_validate(body)


@pytest.mark.parametrize('value', [0.0, False, '0'])
def test_integer_literals_do_not_accept_float_bool_or_string(value):
    body = document()
    body['spatial']['coordinate_base'] = value
    with pytest.raises(ValidationError, match='INTEGER_LITERAL_TYPE_INVALID'):
        c.DataModelV2.model_validate(body)


@pytest.mark.parametrize('value', [0, 0.0, 'false'])
def test_boolean_literals_do_not_accept_integer_float_or_string(value):
    body = dict(kind='region_map_policy', order='document_regions', add='last_add_wins', erase='clear',
                uncertain='clear', key='source_id+region_id', unknown_value=-1,
                changes_label_map=value, changes_raster_rule_version=False)
    with pytest.raises(ValidationError, match='BOOLEAN_LITERAL_TYPE_INVALID'):
        c.RegionMapPolicy.model_validate(body)


def test_dispatch_fields_are_forbidden_inside_parameter_trees():
    with pytest.raises(ValidationError, match='PARAMETER_DISPATCH_FIELD_FORBIDDEN'):
        c.TransformStep.model_validate(step(params={'nested': [{'handler': 'arbitrary.call'}]}))


def test_native_missing_statistics_and_iso_calendar_are_checked():
    body = document()
    body['missing']['infinity_count'] = None
    with pytest.raises(ValidationError, match='NATIVE_MISSING_STATISTICS_REQUIRED'):
        c.DataModelV2.model_validate(body)
    body = document()
    body['export']['created_at'] = '2026-99-07T10:00:00Z'
    with pytest.raises(ValidationError):
        c.DataModelV2.model_validate(body)


def test_contract_import_has_no_io_business_or_algorithm_dependencies():
    code = '''
import sys
sys.path.insert(0, 'src-python')
import spectrumagent.contracts
for prefix in ('numpy', 'backend', 'spectrumagent.annotation', 'spectrumagent.agent', 'h5py'):
    assert not any(name == prefix or name.startswith(prefix + '.') for name in sys.modules), prefix
'''
    subprocess.run([sys.executable, '-B', '-c', code], cwd=ROOT, check=True, capture_output=True, text=True)
    source = (ROOT / 'src-python/spectrumagent/contracts/schema_v2.py').read_text('utf-8')
    assert 'write_text(' not in source and 'read_text(' not in source and 'open(' not in source


def test_contract_documents_have_no_unresolved_markers():
    for path in (ROOT / 'docs/contracts').glob('*.md'):
        text = path.read_text('utf-8')
        assert 'TO'+'DO' not in text and '待'+'定' not in text
    assert 'region_id' in (ROOT/'docs/contracts/data-model-v2.md').read_text('utf-8')
