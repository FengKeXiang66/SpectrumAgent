import csv
import json
import os
from pathlib import Path

import pytest
from pydantic import ValidationError

from spectrumagent.agent.tools import ToolRegistry
from spectrumagent.csv_store.models import Closed, Mapping
from spectrumagent.csv_store.probe import build_llm_probe_summary, probe_csv_file
from spectrumagent.csv_store.store import sha
from spectrumagent.data import DataError
from spectrumagent.tasks.service import digest
from test_csv_primary_store import csv_env, external, mapping
from test_experiment_conversation import application, workspace


def write_csv(path, headers, rows, *, delimiter=',', encoding='utf-8', preamble=''):
    with path.open('w', encoding=encoding, newline='') as stream:
        stream.write(preamble)
        writer = csv.writer(stream, delimiter=delimiter, lineterminator='\r\n')
        writer.writerow(headers)
        writer.writerows(rows)
    return path


def wavelength_headers():
    return [f'{374.14 + 641.18 * (i / 299) ** 1.1:.6g}' for i in range(300)]


def test_nonuniform_wide_table_without_unit(tmp_path):
    path = write_csv(tmp_path/'wide.csv', ['Sample ID', *wavelength_headers(), 'Fertility status'],
                     [[f'egg-{i}', *[0.2 + i/1000]*300, str(i%2)] for i in range(12)])
    result = probe_csv_file(path)
    assert result['layout_kind'] == 'wide_spectral'
    section, = result['feature_sections']
    assert (section['col_start'], section['col_end'], section['count']) == ('C2', 'C301', 300)
    assert section['strictly_increasing'] and not section['uniform_step']
    assert section['spacing_min'] < section['spacing_max']
    assert section['header_kind'] == 'numeric_header_no_unit'
    assert section['wavelength_unit'] is None and section['wavelength_unit_candidate'] is None
    assert section['wavelength_unit_status'] == 'needs_confirmation'
    assert result['needs_confirmation'] == ['wavelength_unit']
    assert [col['ref'] for col in result['identifier_candidates']] == ['C1']
    assert [col['ref'] for col in result['target_candidates']] == ['C302']


def test_target_candidates_group_clues_and_quoted_values(tmp_path):
    path = write_csv(tmp_path/'targets.csv', ['样品编号', '900nm', '905nm', '人工判定', '设备判定'],
                     [[f'组{i//2}', 0.1, 0.2, '塑料,"PE"' if i % 2 else 'PET', 'A' if i % 2 else 'B']
                      for i in range(6)])
    result = probe_csv_file(path)
    assert result['preview'][1][3] == '塑料,"PE"'
    assert [c['name'] for c in result['target_candidates']] == ['人工判定', '设备判定']
    assert any('C4、C5' in item for item in result['ambiguities'])
    assert 'target_column' in result['needs_confirmation']
    assert not result['identifier_candidates']
    assert '仅为分组线索' in result['group_candidates'][0]['reason']
    section, = result['feature_sections']
    assert section['header_kind'] == 'numeric_header_with_unit'
    assert section['wavelength_unit_candidate'] == 'nm' and section['wavelength_unit'] is None
    assert section['wavelength_unit_status'] == 'needs_confirmation'
    assert section['strictly_increasing'] and section['uniform_step']


@pytest.mark.parametrize('headers', [['900', '905'], [f'f{i:06d}' for i in range(1, 101)],
                                    ['band_1', 'band_2'], ['1 μm', '1.1 um'], ['800 cm-1', '900 cm⁻¹']])
def test_unlabeled_table_with_wavelengths_or_indices(tmp_path, headers):
    path = write_csv(tmp_path/'unlabeled.csv', headers, [[0.1]*len(headers), [0.2]*len(headers)])
    result = probe_csv_file(path)
    assert result['layout_kind'] == 'wide_spectral'
    assert result['unlabeled_candidate'] and not result['target_candidates']
    section, = result['feature_sections']
    if headers[0].startswith(('f', 'band')):
        assert section['header_kind'] == 'band_index_only'
        assert section['wavelength_source_missing']
        assert 'wavelength_source' in result['needs_confirmation']
    else:
        assert not section['wavelength_source_missing']
        assert section['wavelength_unit'] is None
        assert section['wavelength_unit_candidate'] == (
            'um' if 'μm' in headers[0] else 'cm-1' if 'cm-1' in headers[0] else None)


def test_unlabeled_table_can_be_published(csv_env, tmp_path):
    _, worker, caller = csv_env
    body = external(csv_env, tmp_path)
    assert probe_csv_file(body.source.path)['unlabeled_candidate']
    review = worker.prepare(caller, body)
    published = worker.commit(caller, review['operation_ref'], review['review_token'])
    dataset = worker.store.read(published['dataset']['id'], cache=False)
    assert dataset.metadata.targets.kind == 'none'
    assert dataset.table.y == (None, None)


@pytest.mark.parametrize('delimiter', ['\t', ';'])
def test_preamble_gb18030_and_user_confirmed_publish(csv_env, tmp_path, delimiter):
    _, worker, caller = csv_env
    rows = [[0.1, 0.2, '塑料'], [0.3, 0.4, '纸'], [0.5, 0.6, '塑料']]
    path = write_csv(tmp_path/'仪器.csv', ['900', '905', '材质'], rows, delimiter=delimiter, encoding='gb18030',
                     preamble=f'导出说明\r\n仪器{delimiter}光谱仪\r\n\r\n')
    raw = path.read_bytes()
    result = probe_csv_file(path)
    assert result['layout_kind'] == 'wide_spectral'
    assert (result['encoding'], result['delimiter'], result['header_row'], result['data_start_row']) == (
        'gb18030', delimiter, 3, 4)
    assert '第 4 行为表头' in result['header_reason']
    with pytest.raises(DataError, match='编码'):
        probe_csv_file(path, encoding='utf-8-sig')
    explicit = probe_csv_file(path, encoding='gb18030', delimiter=delimiter, header_row=3)
    assert explicit['preview'] == result['preview']
    config = mapping(target='classification')
    config.update(encoding=result['encoding'], delimiter=delimiter, header_row=3,
                  feature_columns=['900', '905'], target_column='材质')
    config['axis'].update(axis_kind='wavelength', wavelengths=[900, 905], wavelength_unit='nm')
    body = external(csv_env, tmp_path, raw=raw, config=config)
    review = worker.prepare(caller, body)
    published = worker.commit(caller, review['operation_ref'], review['review_token'])
    record = published['dataset']
    dataset = worker.store.read(record['id'], cache=False)
    assert record['n_samples'] == 3
    assert dataset.table.X == tuple(tuple(row[:2]) for row in rows)
    assert dataset.table.y == tuple(row[2] for row in rows)
    assert dataset.metadata.axis.wavelengths == [900, 905]
    assert dataset.metadata.axis.wavelength_unit == 'nm'
    assert worker.store.download(record['id'], 'original.csv') == raw == path.read_bytes()
    evidence = json.loads(worker.store.download(record['id'], 'evidence.json'))
    assert evidence['provenance']['mapping']['delimiter'] == delimiter
    assert evidence['provenance']['mapping']['header_row'] == 3

    canonical = worker.store.root() / record['data_relative']
    inspected = probe_csv_file(canonical)
    assert inspected['layout_kind'] == 'canonical_sa_csv_3'
    assert inspected['canonical_declarations']['axis']['wavelengths'] == [900, 905]
    assert inspected['feature_sections'][0]['wavelength_unit_status'] == 'declared'
    with pytest.raises(DataError, match='规范表使用'):
        probe_csv_file(canonical, delimiter=';')
    forged = tmp_path/'forged'
    forged.mkdir()
    (forged/'data.csv').write_bytes(canonical.read_bytes())
    (forged/'metadata.json').write_bytes(canonical.with_name('metadata.json').read_bytes())
    evidence['batch']['row_ids'].reverse()
    (forged/'evidence.json').write_text(json.dumps(evidence), encoding='utf-8')
    result = probe_csv_file(forged/'data.csv')
    assert result['layout_kind'] != 'canonical_sa_csv_3'
    assert any('配套文件未通过' in issue for issue in result['ambiguities'])


def test_legacy_request_identity_and_strict_mapping(csv_env, tmp_path):
    _, worker, caller = csv_env
    body = external(csv_env, tmp_path)
    request = body.model_dump(mode='json', exclude={'ordinary_without_complete_batches', 'client_request_id', 'new_import_intent'})
    request['mapping'] = mapping()
    request['source']['path'] = os.path.normcase(str(Path(body.source.path).resolve()))
    assert worker.request_identity(caller, body)[2] == digest(request)
    for field, value in [('delimiter', ';'), ('header_row', 1)]:
        amended = Mapping.model_validate({**mapping(), field: value})
        assert worker.request_identity(caller, body.model_copy(update={'mapping': amended}))[2] != digest(request)
    for fields in ({'delimiter': '|'}, {'header_row': -1}, {'header_row': True}):
        with pytest.raises(ValidationError):
            Mapping.model_validate({**mapping(), **fields})


def test_probe_keeps_bad_rows_and_reports_quality(tmp_path):
    rows = [['', '0.2', '失效', 'A'], ['noise', 'Inf', '失效', 'B'], ['0.5', 'NaN', '失效', 'A'],
            ['0.6', '0.1', '失效', ''], ['0.1', '0.2'], ['0.4', '0.3', '失效', 'B']]
    path = write_csv(tmp_path/'dirty.csv', ['900', '905', '910', 'label'], rows)
    before = sha(path.read_bytes())
    result = probe_csv_file(path, preview_rows=8)
    assert result['sha256'] == before == sha(path.read_bytes())
    assert result['layout_kind'] == 'wide_spectral'
    assert result['row_count'] == 6 and result['irregular_rows'] == 1
    assert result['preview'] == rows
    section, = result['feature_sections']
    assert (section['empty_count'], section['non_numeric_count'], section['non_finite_count']) == (1, 6, 2)
    assert result['target_candidates'][0]['empty_count'] == 1
    duplicate = write_csv(tmp_path/'headers.csv', ['900', '900', ''], [[1, 2, 3], [4, 5, 6]])
    info = probe_csv_file(duplicate)
    assert info['duplicate_columns'] == ['900'] and info['empty_header_cells'] == 1


@pytest.mark.parametrize('headers,rows,expected', [
    (['source', 'sample_id', 'batch'], [['a.hdr', 1, 2], ['b.hdr', 1, 3]], 'auxiliary_table'),
    (['wavelength', 'A', 'B'], [[900+i, 0.1, 0.2] for i in range(6)], 'suspected_transposed'),
    (['样品编号', '波长', '反射率'], [['a', 900, 0.1], ['a', 905, 0.2], ['b', 900, 0.2]], 'suspected_long'),
    (['note', 'remark'], [['text', 'A'], ['text', 'B']], 'ambiguous'),
])
def test_unsupported_layouts_are_reported_without_reordering(tmp_path, headers, rows, expected):
    result = probe_csv_file(write_csv(tmp_path/'layout.csv', headers, rows))
    assert result['layout_kind'] == expected
    assert result['layout_reason'] and not result['feature_sections']
    assert result['preview'] == [[str(item) for item in row] for row in rows[:5]]


def test_two_column_metadata_and_multiline_csv_records(tmp_path):
    path = write_csv(tmp_path/'quoted.csv', ['900', '905'], [[1, 2], [3, 4]],
                     preamble='仪器;光谱仪\r\n导出日期;2026-12-11\r\n', delimiter=';')
    assert probe_csv_file(path)['header_row'] == 2
    path = write_csv(path, ['900', '905', 'label'], [[1, 2, 'line A\nline B'], [3, 4, 'line C']],
                     preamble='仪器说明\r\n')
    result = probe_csv_file(path)
    assert (result['header_row'], result['data_start_row'], result['row_count']) == (1, 2, 2)
    assert result['preview'][0][2] == 'line A\nline B'


def test_delimiter_tie_is_unresolved(tmp_path):
    path = tmp_path/'tie.csv'
    path.write_bytes(b'a,b;c\nx,y;z\nw,v;u\n')
    probe = probe_csv_file(path)
    assert probe['layout_kind'] == 'ambiguous' and probe['delimiter'] is None
    assert probe['row_count'] is None and probe['column_count'] is None
    assert '多个分隔符' in probe['ambiguities'][0]
    assert probe_csv_file(path, delimiter=';')['columns'] == ['a,b', 'c']


def test_option_a_summary_contains_only_safe_structure_and_passes_tool_registry(tmp_path):
    path = tmp_path/'client_a_data.csv'
    headers = ['Sample ID', *wavelength_headers(), 'label', r'C:\secret_client\proj\client_a_data.csv',
               '/tmp/user/private field', r'\\server\share\contract', 'name@client.test',
               '客户 123456789012345', 'client_a_data.csv', '中文'*80]
    rows = [[f'CUST_SECRET_00{i}', *[0.8123456]*300, 'SECRET_CLASS_ALPHA' if i % 2 else 'SECRET_CLASS_BETA',
             'secret'] + ['']*6 for i in range(6)]
    result = probe_csv_file(write_csv(path, headers, rows))
    assert result['preview'][0][1] == '0.8123456' and result['profiles'][1]['minimum'] == 0.8123456
    summary = build_llm_probe_summary(result, source_ref='C_CSV_1')
    expanded = {key: json.loads(value) if key.endswith('_json') else value for key, value in summary.items()}
    packed = json.dumps(expanded, ensure_ascii=False)
    for secret in ('secret_client', '/tmp/user', 'private field', 'share', 'client_a_data', 'CUST_SECRET_',
                   'SECRET_CLASS_', '0.8123456', 'name@client.test', '123456789012345', '"preview"', str(path)):
        assert secret not in packed
    assert len(expanded['columns_json']) == 9
    assert expanded['feature_sections_json'][0]['count'] == 300
    assert expanded['feature_sections_json'][0]['col_end'] == 'C301'
    assert max(len(column['name']) for column in expanded['columns_json']) <= 64
    with pytest.raises(ValueError):
        build_llm_probe_summary(result, source_ref=str(path))
    registry = ToolRegistry()
    registry.register('test.probe_summary', Closed, 'Test the actual result validator', lambda _: summary)
    assert registry.invoke('test.probe_summary', {}) == summary
