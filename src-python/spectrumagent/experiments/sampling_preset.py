"""Row-local transforms shared by the chat preview and new training drafts."""
from typing import Literal

import numpy as np

from spectrumagent.data import DataError
from .pipeline import SpectralPipeline
from .schema import L2, SNV

Preset = Literal['raw', 'snv', 'l2']
LABELS = {'raw':'保留原谱', 'snv':'SNV 标准化', 'l2':'L2 归一化'}


def steps(preset: Preset):
    if preset == 'raw':
        return []
    if preset == 'snv':
        return [SNV(op='snv', ddof=1)]
    if preset == 'l2':
        return [L2(op='l2')]
    raise ValueError('未知预处理方式')


def configure(document, preset: Preset):
    document['preprocessing'] = [step.model_dump() for step in steps(preset)]


def compare(row, preset: Preset):
    raw = np.asarray(row, dtype=np.float64).reshape(1, -1)
    if raw.size < 2 or not np.isfinite(raw).all():
        raise DataError('EXPERIMENT_DEGENERATE', '第一条光谱缺少有效波段，无法预览。')
    if preset == 'snv' and raw.std(ddof=1) <= 1e-12:
        raise DataError('EXPERIMENT_DEGENERATE', '第一条光谱几乎没有起伏，无法做 SNV。')
    if preset == 'l2' and np.linalg.norm(raw) <= 1e-12:
        raise DataError('EXPERIMENT_DEGENERATE', '第一条光谱的强度接近零，无法做 L2 归一化。')
    result = SpectralPipeline(steps(preset)).fit_transform(raw)
    # Share the same positions in both plots, even for a very long axis.
    indices = np.linspace(0, raw.size - 1, min(1024, raw.size), dtype=int)
    return dict(bands=(indices+1).tolist(), original=raw[0,indices].tolist(),
                processed=result[0,indices].tolist(), preset=preset)
