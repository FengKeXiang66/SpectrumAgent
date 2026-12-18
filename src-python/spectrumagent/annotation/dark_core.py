"""Compatibility entry points for transmission-egg-inner-v1 jobs."""
from . import spectral_index
from .spectral_presets import TRANSMISSION_EGG, TRANSMISSION_EGG_V1
from .spectral_units import length_unit


VERSION = TRANSMISSION_EGG['id']
_PARAMS = spectral_index.Parameters.model_validate(TRANSMISSION_EGG_V1)
TARGET_NM = _PARAMS.channels
RATIO_LIMIT = _PARAMS.threshold


def bands(dataset):
    indices = spectral_index.resolve(dataset, _PARAMS, range(dataset.shape[2]))
    scale = 1000 if length_unit(dataset.metadata) == 'um' else 1
    return indices, [dataset.wavelengths[i] * scale for i in indices]


def detect(dataset, indices, check):
    proposal = spectral_index.propose(dataset, _PARAMS, indices, check)
    segmented = spectral_index.segment(proposal, _PARAMS, check)
    return [{key: mask[key] for key in ('segmentation', 'area', 'bright_edge')}
            for mask in spectral_index.refine(segmented, _PARAMS, check)]
