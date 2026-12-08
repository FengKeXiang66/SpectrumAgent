"""SA-CSV-3 in-memory codec. No path discovery, publication or scientific transforms."""
import csv
from dataclasses import dataclass
from hashlib import sha256
from io import StringIO
import math
import re
import struct

from .schema_v2 import Matrix, MissingStatistics, SpatialCoordinates
from .schema_v3 import DataModelV3, PREFIX_COLUMNS, RowAlignment, Targets, feature_columns


INTEGER = re.compile(r'(?:0|-[1-9][0-9]*|[1-9][0-9]*)\Z')
INTEGER_DTYPES = {f'{sign}int{bits}': (0 if sign else -(2**(bits-1)), 2**bits-1 if sign else 2**(bits-1)-1)
                  for sign in ('u', '') for bits in (8, 16, 32, 64)}


def number_text(value: int | float, dtype: str) -> str:
    if dtype in INTEGER_DTYPES:
        low, high = INTEGER_DTYPES[dtype]
        if type(value) is not int or not low <= value <= high:
            raise ValueError('CSV_INTEGER_TYPE_OR_RANGE')
        return str(value)
    if dtype not in ('float16', 'float32', 'float64') or type(value) is not float:
        raise ValueError('CSV_FLOAT_TYPE_REQUIRED')
    if math.isnan(value):
        return 'NaN'
    if math.isinf(value):
        return 'Inf' if value > 0 else '-Inf'
    if dtype != 'float64':
        try:
            stored = struct.unpack('e' if dtype == 'float16' else 'f', struct.pack('e' if dtype == 'float16' else 'f', value))[0]
        except (OverflowError, struct.error) as error:
            raise ValueError('CSV_FLOAT_RANGE') from error
        if stored != value:
            raise ValueError('CSV_VALUE_NOT_STORAGE_PRECISION')
    return repr(value)


def parse_number(text: str, dtype: str) -> int | float:
    if dtype in INTEGER_DTYPES:
        if not INTEGER.fullmatch(text):
            raise ValueError('CSV_INTEGER_TEXT_INVALID')
        value = int(text)  # Never pass integer values through float.
    elif dtype in ('float16', 'float32', 'float64'):
        if text in ('NaN', 'Inf', '-Inf'):
            value = {'NaN': float('nan'), 'Inf': float('inf'), '-Inf': float('-inf')}[text]
        else:
            try:
                value = float(text)
            except ValueError as error:
                raise ValueError('CSV_FLOAT_TEXT_INVALID') from error
            if not math.isfinite(value):
                raise ValueError('CSV_FLOAT_OVERFLOW_OR_TOKEN')
    else:
        raise ValueError('CSV_DTYPE_UNSUPPORTED')
    if number_text(value, dtype) != text:
        raise ValueError('CSV_NONCANONICAL_NUMBER')
    return value


def target_text(value: int | float | str | None, targets: Targets) -> str:
    if value is None:
        return ''
    if targets.kind == 'none':
        raise ValueError('CSV_TARGET_NONE_HAS_VALUE')
    if targets.dtype == 'utf8':
        if type(value) is not str or value not in targets.classes:
            raise ValueError('CSV_CLASS_UNKNOWN')
        return value
    text = number_text(value, 'int64' if targets.dtype == 'integer' else 'float64')
    if targets.kind == 'classification' and text not in targets.classes:
        raise ValueError('CSV_CLASS_UNKNOWN')
    if targets.kind == 'regression' and type(value) is float and not math.isfinite(value):
        raise ValueError('CSV_TARGET_NONFINITE')
    return text


def parse_target(text: str, targets: Targets):
    if text == '':
        return None
    if targets.kind == 'none':
        raise ValueError('CSV_TARGET_NONE_HAS_VALUE')
    value = text if targets.dtype == 'utf8' else parse_number(text, 'int64' if targets.dtype == 'integer' else 'float64')
    target_text(value, targets)
    return value


def missing_statistics(X: list | tuple, y: list | tuple, targets: Targets) -> MissingStatistics:
    targets = Targets.model_validate(targets.model_dump())
    if not X or not X[0] or len(X) != len(y) or any(len(row) != len(X[0]) for row in X):
        raise ValueError('CSV_MATRIX_SHAPE')
    if any(type(value) not in (int, float) for row in X for value in row):
        raise ValueError('CSV_NUMERIC_VALUES_REQUIRED')
    for value in y:
        target_text(value, targets)
    rows = [sum(type(v) is float and math.isnan(v) for v in row) for row in X]
    columns = [sum(type(row[i]) is float and math.isnan(row[i]) for row in X) for i in range(len(X[0]))]
    return MissingStatistics.model_validate(dict(row_missing_storage='embedded', row_missing_counts=rows,
        rows_with_missing=sum(v > 0 for v in rows), max_row_missing=max(rows), row_missing_ref=None, row_missing_sha256=None,
        column_missing_counts=columns, all_missing_columns=[i for i, v in enumerate(columns) if v == len(X)],
        infinity_count=sum(type(v) is float and math.isinf(v) for row in X for v in row),
        policy='preserve', target_policy='no_implicit_fill_or_drop'))


def _prefix(rows: RowAlignment, spatial: SpatialCoordinates, i: int) -> list[str]:
    values = [rows.row_ids[i], rows.source_ids[i], rows.region_ids[i], rows.sample_ids[i], rows.batch_ids[i], rows.group_ids[i],
              spatial.rows[i], spatial.cols[i]]
    return ['' if value is None else str(value) for value in values]


def encode_csv(X: list | tuple, y: list | tuple, *, matrix: Matrix, targets: Targets,
               rows: RowAlignment, spatial: SpatialCoordinates) -> bytes:
    """Encode already typed stored values. Caller supplies fragments, then seals metadata."""
    matrix = Matrix.model_validate(matrix.model_dump())
    targets = Targets.model_validate(targets.model_dump())
    rows = RowAlignment.model_validate(rows.model_dump())
    spatial = SpatialCoordinates.model_validate(spatial.model_dump())
    if len(matrix.shape) != 2 or matrix.array_name != 'X':
        raise ValueError('CSV_MATRIX_SHAPE')
    n, b = matrix.shape
    if (len(X) != n or len(y) != n or any(len(row) != b for row in X) or
            len(rows.row_ids) != n or len(spatial.rows) != n or len(spatial.cols) != n):
        raise ValueError('CSV_MATRIX_SHAPE')
    if sum(value is None for value in y) != (targets.missing_count if targets.kind != 'none' else n):
        raise ValueError('CSV_TARGET_MISSING_COUNT')
    for source, row, col in zip(rows.source_ids, spatial.rows, spatial.cols):
        if (row is None) != (col is None):
            raise ValueError('COORDINATE_PAIR_REQUIRED')
        if row is not None:
            shape = spatial.source_shapes.get(source)
            if shape is None or row >= shape[0] or col >= shape[1]:
                raise ValueError('COORDINATE_OUT_OF_BOUNDS')
    output = StringIO(newline='')
    writer = csv.writer(output, delimiter=',', quotechar='"', doublequote=True, quoting=csv.QUOTE_MINIMAL, lineterminator='\n')
    writer.writerow([*PREFIX_COLUMNS, *feature_columns(b)])
    for i, row in enumerate(X):
        writer.writerow([*_prefix(rows, spatial, i), target_text(y[i], targets), *[number_text(v, matrix.storage_dtype) for v in row]])
    return output.getvalue().encode('utf-8')


@dataclass(frozen=True)
class CsvTable:
    X: tuple[tuple[int | float, ...], ...]
    y: tuple[int | float | str | None, ...]
    row_info: tuple[dict, ...]


def decode_csv(content: bytes, metadata: DataModelV3 | dict) -> CsvTable:
    """Validate actual caller-provided bytes, order, typed values, statistics and digest."""
    doc = DataModelV3.model_validate(metadata.model_dump() if isinstance(metadata, DataModelV3) else metadata)
    if type(content) is not bytes or content.startswith(b'\xef\xbb\xbf') or b'\r' in content or not content.endswith(b'\n'):
        raise ValueError('CSV_ENCODING_OR_NEWLINE')
    if sha256(content).hexdigest() != doc.csv.sha256:
        raise ValueError('CSV_CONTENT_DIGEST_MISMATCH')
    try:
        reader = list(csv.reader(StringIO(content.decode('utf-8'), newline=''), strict=True))
    except (UnicodeError, csv.Error) as error:
        raise ValueError('CSV_SYNTAX_INVALID') from error
    n, b = doc.matrix.shape
    if not reader or reader[0] != [*PREFIX_COLUMNS, *doc.csv.feature_columns]:
        raise ValueError('CSV_HEADER_MISMATCH')
    if len(reader) != n + 1 or any(len(row) != len(PREFIX_COLUMNS) + b for row in reader[1:]):
        raise ValueError('CSV_MATRIX_SHAPE')
    X, y, info = [], [], []
    for i, row in enumerate(reader[1:]):
        if row[:8] != _prefix(doc.rows, doc.spatial, i):
            raise ValueError('CSV_ROW_IDENTITY_OR_ORDER_MISMATCH')
        value = parse_target(row[8], doc.targets)
        y.append(value)
        X.append(tuple(parse_number(v, doc.matrix.storage_dtype) for v in row[9:]))
        info.append(dict(zip(PREFIX_COLUMNS, [doc.rows.row_ids[i], doc.rows.source_ids[i], doc.rows.region_ids[i],
            doc.rows.sample_ids[i], doc.rows.batch_ids[i], doc.rows.group_ids[i], doc.spatial.rows[i], doc.spatial.cols[i], value])))
    if missing_statistics(X, y, doc.targets) != doc.missing:
        raise ValueError('CSV_MISSING_STATISTICS_MISMATCH')
    if encode_csv(X, y, matrix=doc.matrix, targets=doc.targets, rows=doc.rows, spatial=doc.spatial) != content:
        raise ValueError('CSV_NONCANONICAL_ENCODING')
    return CsvTable(tuple(X), tuple(y), tuple(info))
