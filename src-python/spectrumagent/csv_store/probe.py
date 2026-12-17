"""Read-only CSV inspection and an explicit, separate model-facing projection."""
from collections import Counter
import csv
from io import BytesIO, TextIOWrapper
from itertools import groupby, islice
import json
import math
from pathlib import Path
import re
from statistics import median

from spectrumagent.contracts.csv_v3 import decode_csv
from spectrumagent.contracts.schema_v3 import (
    DataModelV3, PREFIX_COLUMNS, verify_batch_declaration,
    verify_protocol_reference, verify_support,
)
from spectrumagent.data import DataError
from .convert import csv_records
from .store import bounded, fail, json_value, sha


ENCODINGS = ('utf-8-sig', 'gb18030')
DELIMITERS = (',', '\t', ';')
HEADER_SCAN_LINES = 30
PROFILE_DISTINCT_BUDGET = 1_000_000
WAVE = re.compile(r'\s*(\d+(?:\.\d+)?(?:e[+-]?\d+)?)\s*(nm|[uµμ]m|cm[-−]1|cm⁻¹)?\s*', re.I)
BAND = re.compile(r'(?:f|band[\s_-]*)\d+', re.I)
ID = re.compile(r'sample(?:[\s_-]*(?:id|name))?|(?:row|spectrum|source|region)[\s_-]*id|id|样[品本](?:编号|名称)?|编号')
GROUP = re.compile(r'batch(?:[\s_-]*id)?|group(?:[\s_-]*id)?|source|批次|分组|来源')
TARGET = re.compile(r'label|class|target|y|.*status|.*判定|标签|类别|材质|目标值|含量')
WAVE_COLUMN = re.compile(r'wavelength(?:[\s_(-]*(?:nm|um|μm|µm|cm-1)\)?)?|波长(?:[\s_（(]*(?:nm|um|μm|µm|cm-1)[）)]?)?|波数')
VALUE_COLUMN = re.compile(r'value|signal|intensity|reflectance|absorbance|光谱值|强度|反射率|吸光度|数值')
AUX = re.compile(r'split|pair(?:ing|[\s_-]*id)?|role|hdr|source_hdr|annotation|annotation_path|划分|配对|用途|标注')
PREAMBLE_KEY = re.compile(r'(?:instrument|device|export(?:ed)?|comment|remark|date|version|仪器|设备|导出|备注|日期|版本)'
                          r'(?:\s*[:：].*|\s+(?:model|date|time|version)|型号|名称|日期|时间|说明)?', re.I)
PATH_FRAGMENT = re.compile(r'(?i)[a-z]:[\\/]|\\\\|(?<![\w:/])/(?=\S)')
EMAIL = re.compile(r'[\w.+%-]+@[\w.-]+\.[a-z]{2,}', re.I)
LONG_NUMBER = re.compile(r'\d{11,}')
SOURCE_REF = re.compile(r'(?:S[1-9][0-9]{0,8}|C_CSV_[1-9][0-9]{0,8})')


def _stream(raw, encoding):
    return TextIOWrapper(BytesIO(raw), encoding=encoding, newline='')


def _encoding(raw, encoding):
    for candidate in (encoding,) if encoding is not None else ENCODINGS:
        try:
            # Validate through EOF before accepting an encoding. An invalid
            # sequence can be well beyond the small dialect detection sample.
            with _stream(raw, candidate) as stream:
                while stream.read(256 * 1024):
                    pass
            return candidate
        except UnicodeError:
            continue
    fail('CSV 无法按指定或受支持的编码读取。', 'CSV_INPUT_INVALID')


def _header_candidates(raw, encoding, header_row):
    with _stream(raw, encoding) as stream:
        candidates = []
        offset = stream.tell()
        for index, line in enumerate(iter(stream.readline, '')):
            if header_row is not None:
                if index == header_row:
                    return [(index, offset)]
            elif line.strip():
                candidates.append((index, offset))
                if len(candidates) == HEADER_SCAN_LINES:
                    break
            offset = stream.tell()
        return candidates


def _sample(stream, separator):
    rows = []
    try:
        rows.extend(islice(csv_records(stream, separator), 13))
    except csv.Error:
        # If the initial records identify this table, the full read must still
        # report malformed quotes instead of looking for a newer header.
        pass
    return rows


def _format(raw, encoding, delimiter, header_row):
    positions = _header_candidates(raw, encoding, header_row)
    choices = []
    with _stream(raw, encoding) as stream:
        for separator in (delimiter,) if delimiter is not None else DELIMITERS:
            by_width = {}
            for index, offset in positions:
                stream.seek(offset)
                sample = _sample(stream, separator)
                if len(sample) < 2 or not sample[0]:
                    continue
                width = len(sample[0])
                matching = sum(len(row) == width for row in sample[1:])
                if (delimiter is None and width == 1) or (header_row is None and not matching):
                    continue
                # Use agreement to compare widths and delimiters. Later clean
                # observations of the same width cannot replace the first header.
                preamble = bool(header_row is None and width <= 3 and PREAMBLE_KEY.fullmatch(sample[0][0].strip()))
                prior = by_width.get(width)
                support = min(matching, 2)
                if prior:
                    score, _, previous_index, previous_offset = prior
                    support = max(support, score[0])
                    if score[2] or preamble:
                        preamble, index, offset = not score[2], previous_index, previous_offset
                by_width[width] = ((support, width, not preamble), separator, index, offset)
            if by_width:
                choices.append(max(by_width.values(), key=lambda candidate: candidate[0]))
    if not choices:
        return None, '未找到行列一致的主表头，请指定分隔符和表头行。'
    choices.sort(key=lambda choice: choice[0], reverse=True)
    if len(choices) > 1 and choices[0][0] == choices[1][0]:
        return None, '有多个分隔符符合相同的行列结构，请明确分隔符。'
    return choices[0][1:], None


def _canonical(path, raw):
    """Verify the portable part of the bundle without following evidence paths."""
    metadata_path, evidence_path = (path.with_name(name) for name in ('metadata.json', 'evidence.json'))
    if not metadata_path.exists() and not evidence_path.exists():
        return None, None
    try:
        for companion in (metadata_path, evidence_path):
            if companion.is_symlink():
                raise ValueError('sidecar link')
        document = DataModelV3.model_validate(json_value(bounded(metadata_path)))
        decode_csv(raw, document)
        evidence = json_value(bounded(evidence_path))
        expected = {'batch', 'support', 'protocol', 'sources', 'provenance'}
        if not isinstance(evidence, dict) or not expected <= evidence.keys() <= expected | {'states'}:
            raise ValueError('evidence keys')
        if not isinstance(evidence['sources'], list) or not isinstance(evidence['provenance'], dict):
            raise ValueError('evidence types')
        verify_batch_declaration(document, evidence['batch'])
        if document.extraction is not None:
            verify_support(document, evidence['support'])
        elif evidence['support'] is not None:
            raise ValueError('unexpected support evidence')
        if document.protocol_ref is not None:
            verify_protocol_reference(document.protocol_ref, evidence['protocol'])
        elif evidence['protocol'] is not None:
            raise ValueError('unexpected protocol evidence')
    except (DataError, OSError, ValueError, TypeError, KeyError, AttributeError):
        return None, '同目录配套文件未通过 SA-CSV-3 探查校验，请核对配套元数据和证据。'
    return document, None


def _finite(value):
    try:
        number = float(value)
    except (ValueError, OverflowError):
        return None
    return number if math.isfinite(number) else None


def _profile(index, header, counts, row_count):
    nonempty = sum(counts.values())
    nonfinite = nonnumeric = integers = finite_count = 0
    minimum = maximum = None
    for text, count in counts.items():
        number = _finite(text)
        if number is None:
            try:
                float(text)
            except (ValueError, OverflowError):
                nonnumeric += count
            else:
                nonfinite += count
            continue
        finite_count += count
        integers += count if re.fullmatch(r'[+-]?\d+', text.strip()) else 0
        minimum = number if minimum is None else min(minimum, number)
        maximum = number if maximum is None else max(maximum, number)
    dtype = ('empty' if not nonempty else 'text' if nonnumeric == nonempty
             else 'mixed' if nonnumeric else 'integer' if integers == nonempty else 'number')
    return dict(ref=f'C{index + 1}', name=header, inferred_type=dtype,
                non_empty_rate=nonempty / row_count if row_count else 0.0, unique_count=len(counts),
                is_unique=bool(nonempty and nonempty == len(counts)), non_empty_count=nonempty,
                empty_count=row_count - nonempty, non_finite_count=nonfinite, non_numeric_count=nonnumeric,
                finite_count=finite_count, integer_count=integers, minimum=minimum, maximum=maximum)


def _numeric(profile):
    finite = profile['finite_count']
    return finite > 0 and finite >= profile['non_numeric_count']


def _axis(values):
    steps = [right - left for left, right in zip(values, values[1:])]
    strictly_increasing = bool(steps) and all(step > 0 for step in steps)
    typical = median(steps) if steps else None
    uniform = bool(steps) and all(math.isclose(step, typical, rel_tol=1e-8, abs_tol=1e-10) for step in steps)
    return dict(strictly_increasing=strictly_increasing, uniform_step=uniform,
                spacing_min=min(steps) if steps else None, spacing_max=max(steps) if steps else None,
                spacing_median=typical)


def _wave(header):
    match = WAVE.fullmatch(header)
    if match is None or (number := _finite(match[1])) is None or number <= 0:
        return None, None
    unit = match[2]
    return number, ('nm' if unit.lower() == 'nm' else 'um' if unit.lower().endswith('m') else 'cm-1') if unit else None


def _runs(indices):
    return [tuple(value for _, value in run)
            for _, run in groupby(enumerate(indices), lambda item: item[1] - item[0])]


def _features(profiles, names, waves):
    explicit = [i for i, name in enumerate(names) if waves[i][0] is not None or BAND.fullmatch(name)]
    explicit_runs = [run for run in _runs(explicit)
                     if len(run) >= 2 and sum(_numeric(profiles[i]) for i in run) >= len(run) / 2]
    if explicit_runs:
        return explicit_runs
    return [run for run in _runs(i for i, p in enumerate(profiles) if _numeric(p)
            and not any(role.fullmatch(names[i]) for role in (ID, GROUP, TARGET, AUX, WAVE_COLUMN)))
            if len(run) >= 2]


def _section(run, profiles, waves, *, canonical_axis=None):
    first, last = run[0], run[-1]
    wave_values, units = zip(*(waves[i] for i in run))
    units = set(units)
    candidate = None
    if canonical_axis is not None:
        kind = 'canonical_metadata'
        wave_values = canonical_axis.wavelengths or ()
        candidate = canonical_axis.wavelength_unit
        status = 'declared' if candidate else 'not_declared'
    elif all(value is not None for value in wave_values) and len(units) == 1:
        candidate = next(iter(units))
        kind = 'numeric_header_with_unit' if candidate else 'numeric_header_no_unit'
        status = 'needs_confirmation'
    else:
        kind = 'band_index_only' if all(BAND.fullmatch(profiles[i]['name'].strip()) for i in run) else 'unknown'
        wave_values = ()
        status = 'needs_confirmation'
    profiles_in_run = [profiles[i] for i in run]
    return dict(col_start=profiles[first]['ref'], col_end=profiles[last]['ref'], count=len(run),
                header_kind=kind, start_header=profiles[first]['name'], end_header=profiles[last]['name'],
                wavelengths=list(wave_values), wavelength_unit=candidate if canonical_axis is not None else None,
                wavelength_unit_candidate=candidate, wavelength_unit_status=status,
                wavelength_source_missing=not bool(wave_values),
                **_axis(wave_values),
                **{key: sum(profile[key] for profile in profiles_in_run)
                   for key in ('empty_count', 'non_numeric_count', 'non_finite_count')})


def _layout(names, aligned_count, increasing, profiles, runs, waves):
    ids = [i for i, name in enumerate(names) if ID.fullmatch(name) or GROUP.fullmatch(name)]
    wave_columns = [i for i, name in enumerate(names) if WAVE_COLUMN.fullmatch(name)]
    value_columns = [i for i, name in enumerate(names) if VALUE_COLUMN.fullmatch(name)]
    if len(names) <= 8 and wave_columns and value_columns:
        if (any(1 <= profiles[i]['unique_count'] < profiles[i]['non_empty_count'] for i in ids)
                and any(_numeric(profiles[i]) for i in wave_columns)
                and any(_numeric(profiles[i]) for i in value_columns)):
            return 'suspected_long', '发现重复样品键及独立波长、数值列；首版暂不支持长表透视。'
    explicit = any(all(waves[i][0] is not None or BAND.fullmatch(names[i]) for i in run) for run in runs)
    if (len(names) >= 3 and (aligned_count >= 5 or 3 <= aligned_count and 0 in wave_columns)
            and (not explicit or 0 in wave_columns) and 0 not in ids
            and increasing
            and all(_numeric(profile) for profile in profiles[1:])):
        return 'suspected_transposed', '首列是递增正数序列，后续列为数值样品候选；首版暂不支持自动转置。'
    if runs:
        return 'wide_spectral', '发现连续数值特征列区段，观测按行排列。'
    if len(names) <= 12 and any(i in ids or AUX.fullmatch(name) for i, name in enumerate(names)):
        return 'auxiliary_table', '表头包含样品、批次、来源或划分字段，未发现成段的数值光谱列。'
    return 'ambiguous', '未能确认表格方向或连续数值特征区段。'


def _roles(profiles, names, feature_indices):
    targets, identifiers, groups = [], [], []
    for i, profile in enumerate(profiles):
        if i in feature_indices or not profile['non_empty_count']:
            continue
        name, count, unique = names[i], profile['non_empty_count'], profile['unique_count']
        field = dict(ref=profile['ref'], name=profile['name'])
        if ID.fullmatch(name) and unique / count >= .95:
            identifiers.append(dict(field, reason='名称指向标识，非空值近乎唯一。'))
        elif (ID.fullmatch(name) or GROUP.fullmatch(name)) and unique < count:
            groups.append(dict(field, reason='标识或分组字段出现重复值，仅为分组线索。'))
        elif not (ID.fullmatch(name) or GROUP.fullmatch(name) or AUX.fullmatch(name)
                  or WAVE_COLUMN.fullmatch(name) or VALUE_COLUMN.fullmatch(name)):
            discrete = profile['inferred_type'] in ('text', 'integer') or (
                profile['inferred_type'] == 'mixed' and profile['integer_count'] + profile['non_numeric_count'] == count)
            named = bool(TARGET.fullmatch(name))
            if discrete and unique <= 20 and (named or 2 <= unique <= max(2, count // 3) and unique < count):
                targets.append(dict(field, suggested_target_kind='classification', reason='低基数离散值' + ('，列名也指向目标。' if named else '。'),
                                    empty_count=profile['empty_count']))
            elif profile['inferred_type'] in ('number', 'integer') and unique > 1:
                targets.append(dict(field, suggested_target_kind='regression', reason='数值连续或高基数，请确认用途。',
                                    empty_count=profile['empty_count']))
    return targets, identifiers, groups


def _inspect_rows(raw, encoding, separator, offset, preview_rows):
    """Keep exact frequencies, the requested preview and first-column order.

    A wide, high-cardinality table may need several passes. Rewind the same
    immutable byte snapshot and narrow the column window rather than holding
    every cell or approximating counts. A single column is always completed.
    """
    preview, profiles = [], []
    total = aligned = 0
    previous, increasing = 0.0, True
    with _stream(raw, encoding) as stream:
        stream.seek(offset)
        reader = csv_records(stream, separator)
        headers = next(reader)
        header_lines = reader.line_num
        width = len(headers)
        window = width
        while len(profiles) < width:
            start = len(profiles)
            if start:
                stream.seek(offset)
                reader = csv_records(stream, separator)
                next(reader)
            counters = [{} for _ in range(min(window, width - start))]
            distinct = 0
            for row in reader:
                if not start:
                    total += 1
                    if total <= preview_rows:
                        preview.append(row)
                if len(row) != width:
                    continue
                if not start:
                    aligned += 1
                    if increasing:
                        value = _finite(row[0])
                        increasing = value is not None and value > previous
                        previous = value
                for i, counts in enumerate(counters, start):
                    text = row[i]
                    if text.strip():
                        count = counts.get(text, 0)
                        counts[text] = count + 1
                        if not count:
                            distinct += 1
                if distinct > PROFILE_DISTINCT_BUDGET and len(counters) > 1:
                    window = len(counters) // 2
                    del counters[window:]
                    distinct = sum(map(len, counters))
            for i, counts in enumerate(counters, start):
                profiles.append(_profile(i, headers[i], counts, aligned))
            del counters, counts
    return headers, header_lines, preview, profiles, total, aligned, increasing


def probe_csv_file(path, *, encoding=None, delimiter=None, header_row=None, preview_rows=5):
    """Return local-only facts. Header and first data line are zero-based physical lines."""
    if (encoding is not None and encoding not in ENCODINGS or delimiter is not None and delimiter not in DELIMITERS
            or header_row is not None and (type(header_row) is not int or header_row < 0)
            or type(preview_rows) is not int or preview_rows < 0):
        fail('CSV 探查参数不合法。', 'CSV_INPUT_INVALID')
    path = Path(path)
    raw = bounded(path)
    encoding = _encoding(raw, encoding)
    canonical, warning = _canonical(path, raw)
    result = dict(filename=path.name, sha256=sha(raw), encoding=encoding, delimiter=None, header_row=None,
                  data_start_row=None, columns=[], preview=[], row_count=None, column_count=None, layout_kind='ambiguous',
                  profiles=[], feature_sections=[], target_candidates=[], identifier_candidates=[], group_candidates=[],
                  unlabeled_candidate=False, duplicate_columns=[], empty_header_cells=0, irregular_rows=0,
                  ambiguities=[warning] if warning else [], needs_confirmation=[], layout_reason='')
    if canonical is not None:
        delimiter, header_row = delimiter if delimiter is not None else ',', header_row if header_row is not None else 0
        if encoding != 'utf-8-sig' or delimiter != ',' or header_row != 0:
            fail('SA-CSV-3 规范表使用 UTF-8、逗号和首行表头。', 'CSV_INPUT_INVALID')
    format_, issue = _format(raw, encoding, delimiter, header_row)
    if issue:
        result['ambiguities'].append(issue)
        result.update(layout_reason=issue, needs_confirmation=['parse_layout'])
        return result
    separator, index, offset = format_
    try:
        headers, header_lines, preview, profiles, total, aligned, increasing = _inspect_rows(
            raw, encoding, separator, offset, preview_rows)
    except csv.Error as error:
        raise DataError('CSV_INPUT_INVALID', '表头或数据区的 CSV 引号格式不合法。') from error

    width = len(headers)
    names = [name.strip().casefold() for name in headers]
    waves = [_wave(name) for name in names]
    if canonical is not None:
        layout, reason = 'canonical_sa_csv_3', 'CSV 内容及配套声明匹配 SA-CSV-3。'
        runs = [tuple(range(len(PREFIX_COLUMNS), width))]
    else:
        runs = _features(profiles, names, waves)
        layout, reason = _layout(names, aligned, increasing, profiles, runs, waves)
    sections, targets, identifiers, groups = [], [], [], []
    if layout in ('wide_spectral', 'canonical_sa_csv_3'):
        sections = [_section(run, profiles, waves, canonical_axis=canonical.axis if canonical else None) for run in runs]
        targets, identifiers, groups = _roles(profiles, names, {i for run in runs for i in run})
        if canonical is not None:
            target = profiles[PREFIX_COLUMNS.index('y')]
            targets = [] if canonical.targets.kind == 'none' else [dict(ref=target['ref'], name=target['name'],
                reason='SA-CSV-3 元数据声明目标。', empty_count=target['empty_count'])]
    duplicate_columns = [name for name, count in Counter(headers).items() if count > 1]
    result.update(layout_kind=layout, layout_reason=reason, delimiter=separator, header_row=index, data_start_row=index + header_lines,
                  columns=headers, preview=preview, row_count=total, column_count=width, profiles=profiles,
                  feature_sections=sections, target_candidates=targets, identifier_candidates=identifiers,
                  group_candidates=groups, unlabeled_candidate=layout in ('wide_spectral', 'canonical_sa_csv_3') and not targets,
                  duplicate_columns=duplicate_columns, empty_header_cells=sum(not name.strip() for name in headers),
                  irregular_rows=total - aligned)
    if index:
        result['header_reason'] = f'跳过前 {index} 个物理行，第 {index + 1} 行为表头。'
    if canonical is not None:
        result['canonical_declarations'] = {name: getattr(canonical, name).model_dump(mode='json')
                                            for name in ('axis', 'targets', 'values', 'batch_declaration')}
    _confirmations(result)
    return result


def _confirmations(result):
    ambiguities, needs = result['ambiguities'], result['needs_confirmation']
    if result['irregular_rows']:
        ambiguities.append('有数据记录列数不一致；列画像仅统计对齐记录，预览保留原记录。')
        needs.append('irregular_rows')
    if result['empty_header_cells'] or result['duplicate_columns']:
        ambiguities.append('表头含空列名或重复列名。')
        needs.append('header_columns')
    if result['layout_kind'] in ('ambiguous', 'suspected_transposed', 'suspected_long'):
        ambiguities.append(result['layout_reason'])
        needs.append('layout')
    if result['layout_kind'] != 'wide_spectral':
        return
    if len(result['target_candidates']) > 1:
        ambiguities.append('有多个目标列候选：' + '、'.join(col['ref'] for col in result['target_candidates']) + '。')
        needs.append('target_column')
    if len(result['feature_sections']) > 1:
        ambiguities.append('有多个连续数值区段，请核对光谱列范围。')
        needs.append('feature_columns')
    if any(section['wavelength_source_missing'] for section in result['feature_sections']):
        ambiguities.append('波段编号或列名无法确定物理波长，需要配套波长声明。')
        needs.append('wavelength_source')
    if any(section['wavelengths'] for section in result['feature_sections']):
        needs.append('wavelength_unit')
    if any(section['wavelengths'] and not section['strictly_increasing'] for section in result['feature_sections']):
        ambiguities.append('波长表头并非严格递增，请核对波长顺序。')
        needs.append('wavelength_order')


def _clean_header(value, filename):
    value = ''.join(char if char.isprintable() else ' ' for char in value)
    if PATH_FRAGMENT.search(value) or '\\' in value or re.search(r'\S/\S', value):
        return '[本地路径已隐藏]'
    if filename:
        for name in (filename, Path(filename).stem):
            if name:
                value = re.sub(re.escape(name), '[文件名已隐藏]', value, flags=re.I)
    return LONG_NUMBER.sub('[编号已隐藏]', EMAIL.sub('[邮箱已隐藏]', value))[:64]


def build_llm_probe_summary(probe_result, *, source_ref: str) -> dict[str, str | int | float | bool | None]:
    """Project only reviewed fields. Exact cell extrema and all cell text stay local."""
    if not isinstance(source_ref, str) or not SOURCE_REF.fullmatch(source_ref):
        raise ValueError('CSV 探查需要合法的会话内输入引用。')
    result = probe_result
    filename = result['filename']
    folded = set()
    sections = []
    for section in result['feature_sections']:
        projected = {key: section[key] for key in (
            'col_start', 'col_end', 'count', 'header_kind', 'wavelength_unit_candidate', 'wavelength_unit_status',
            'wavelength_source_missing', 'strictly_increasing', 'uniform_step', 'empty_count',
            'non_finite_count', 'non_numeric_count',
        )}
        for key in ('start_header', 'end_header'):
            projected[key] = _clean_header(section[key], filename)
        if section['count'] > 12:
            folded.update(range(int(section['col_start'][1:]), int(section['col_end'][1:]) + 1))
        sections.append(projected)
    roles = {item['ref']: role for key, role in (('target_candidates', 'target'),
             ('identifier_candidates', 'identifier'), ('group_candidates', 'group')) for item in result[key]}
    columns = []
    for profile in result['profiles']:
        ref = profile['ref']
        if int(ref[1:]) not in folded:
            columns.append({**{key: profile[key] for key in (
                'ref', 'inferred_type', 'non_empty_rate', 'unique_count', 'is_unique', 'empty_count',
                'non_finite_count', 'non_numeric_count')}, 'name': _clean_header(profile['name'], filename),
                'candidate_role': roles.get(ref)})
    summary = {key: result[key] for key in (
        'layout_kind', 'layout_reason', 'encoding', 'delimiter', 'header_row', 'data_start_row', 'row_count',
        'column_count', 'unlabeled_candidate', 'empty_header_cells', 'irregular_rows',
    )}
    summary.update(source_ref=source_ref, duplicate_column_count=len(result['duplicate_columns']))
    structured = dict(columns=columns, feature_sections=sections, ambiguities=result['ambiguities'],
                      needs_confirmation=result['needs_confirmation'])
    for key in ('target_candidates', 'identifier_candidates', 'group_candidates'):
        structured[key] = [{**candidate, 'name': _clean_header(candidate['name'], filename)} for candidate in result[key]]
    summary.update({key + '_json': json.dumps(value, ensure_ascii=False, separators=(',', ':'), allow_nan=False)
                    for key, value in structured.items()})
    return summary
