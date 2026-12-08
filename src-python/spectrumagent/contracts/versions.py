"""Explicit data-document dispatch; existing v2 actions keep their own protocol."""
import json

from .schema_v2 import DataModelV2
from .schema_v3 import DataModelV3


def _pairs(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError('DOCUMENT_DUPLICATE_KEY')
        result[key] = value
    return result


def parse_data_document(value: dict | str | bytes) -> DataModelV2 | DataModelV3:
    if isinstance(value, bytes):
        if value.startswith(b'\xef\xbb\xbf'):
            raise ValueError('DOCUMENT_UTF8_BOM_FORBIDDEN')
        value = value.decode('utf-8')
    if isinstance(value, (str, bytes)):
        def reject(token):
            raise ValueError('DOCUMENT_NONFINITE_JSON')
        value = json.loads(value, object_pairs_hook=_pairs, parse_constant=reject)
    if type(value) is not dict:
        raise ValueError('DATA_DOCUMENT_OBJECT_REQUIRED')
    version = value.get('schema_version')
    if type(version) is not int or version not in (2, 3):
        raise ValueError('DATA_DOCUMENT_VERSION_UNSUPPORTED')
    if value.get('kind') != f'data_model_v{version}':
        raise ValueError('DATA_DOCUMENT_KIND_VERSION_MISMATCH')
    return (DataModelV2 if version == 2 else DataModelV3).model_validate(value)
