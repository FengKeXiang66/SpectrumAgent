"""Measurement declarations describe readings. They never transform samples."""
from typing import Annotated, Literal, get_args
from unicodedata import normalize

from pydantic import BaseModel, ConfigDict, Field, field_validator

from .header import key_name

Text = Annotated[str, Field(max_length=120)]


class Declaration(BaseModel):
    model_config = ConfigDict(extra='forbid', str_strip_whitespace=True)
    imaging: Literal['unknown', 'reflection', 'transmission', 'fluorescence', 'emission'] = 'unknown'
    quantity: Literal['unknown', 'dn', 'intensity', 'reflectance', 'transmittance',
                      'absorbance', 'radiance', 'percent'] = 'unknown'
    calibration: Literal['unknown', 'uncorrected', 'dark_only', 'white_dark', 'calibrated'] = 'unknown'
    processing: Literal['unknown', 'none', 'processed'] = 'unknown'
    instrument: Text = ''
    conditions: Text = ''
    acquisition_batch: Text = ''

    @field_validator('instrument', 'conditions', 'acquisition_batch')
    @classmethod
    def known_text(cls, value):
        return '' if norm(value) in _UNKNOWN | {'none', 'null', '-', '无'} else value


def norm(value):
    return normalize('NFKC', value).strip().casefold()


_UNKNOWN = {'', 'unknown', '未知', '未确认', '不详', 'n/a', 'unspecified'}
LABELS = dict(imaging='成像方式', quantity='物理量', calibration='校正状态', processing='预处理',
              instrument='仪器', conditions='测量条件', acquisition_batch='采集批次')
_KEYS = {
    'imaging': ('imagingmode', 'imagingmethod', 'measurementtype'),
    'quantity': ('physicalquantity', 'quantity'),
    'calibration': ('calibrationstatus', 'correctionstatus'),
    'processing': ('preprocessing', 'processing'),
    'instrument': ('sensortype', 'instrument'),
    'conditions': ('measurementconditions',),
    'acquisition_batch': ('acquisitionbatch',),
}
_ALIASES = {
    'imaging': {'reflectance': 'reflection', 'transmittance': 'transmission', '反射': 'reflection',
                '透射': 'transmission', '荧光': 'fluorescence'},
    'quantity': {'raw dn': 'dn', 'raw_dn': 'dn', '反射率': 'reflectance', '透射率': 'transmittance',
                 '吸光度': 'absorbance', '强度': 'intensity'},
    'calibration': {'white dark': 'white_dark', 'white/dark': 'white_dark', '黑白校正': 'white_dark',
                    'none': 'uncorrected', 'dark only': 'dark_only', '仅暗校正': 'dark_only',
                    '未校正': 'uncorrected', '已校正': 'calibrated'},
}


def header_declaration(metadata):
    # Always derive from explicit source fields. Neither the old value_mode,
    # a reflectance scale factor nor the range of a float cube is evidence.
    fields = {key_name(k): v for k, v in metadata.items()}
    values, conflicts = {}, []
    for field, keys in _KEYS.items():
        allowed = Declaration.model_fields[field].annotation
        for key in keys:
            if key not in fields:
                continue
            value = fields[key]
            if isinstance(value, list) and len(value) == 1:
                value = value[0]
            if not isinstance(value, str) or len(value) > 120:
                conflicts.append(LABELS[field])
                continue
            value = value.strip()
            token = norm(value)
            if token in _UNKNOWN:
                continue
            if field in ('imaging', 'quantity', 'calibration', 'processing'):
                value = _ALIASES.get(field, {}).get(token, token)
                if value not in get_args(allowed):
                    conflicts.append(LABELS[field])
                    continue
            if field in values and norm(values[field]) != norm(value):
                conflicts.append(LABELS[field])
            values[field] = value
    return dict(source='header' if values or conflicts else 'unknown', revision=0,
                values=Declaration(**values).model_dump(), conflicts=sorted(set(conflicts)))


def read_metadata(header, raw, reader):
    return dict(header.metadata, scale_factor=header.scale, scale_applied=not raw,
                scale_source='header' if header.scale_declared else 'default',
                value_mode='raw_dn' if raw else 'scaled',
                value_description=(f'DN原值，未除scale factor={header.scale:g}' if raw else
                                   f'float64，原值 / {header.scale:g}'),
                byte_order=0 if header.dtype.byteorder in ('<', '=', '|') else 1,
                header_offset=header.offset, reader=reader, measurement=header_declaration(header.metadata))


def legacy_metadata(metadata):
    """Upgrade an old record in memory only. A stored factor of 1 has ambiguous origin."""
    if metadata.get('value_mode') == 'reflectance' or 'scale_source' not in metadata:
        result = dict(metadata, measurement=header_declaration(metadata),
                      scale_source='header' if metadata.get('scale_factor', 1) != 1 else 'unknown')
        if metadata.get('scale_applied') or metadata.get('value_mode') == 'reflectance':
            result.update(value_mode='scaled', value_description=f"float64，原值 / {metadata.get('scale_factor', 1):g}")
        return result
    return metadata
